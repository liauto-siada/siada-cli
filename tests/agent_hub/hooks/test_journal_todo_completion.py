"""Exercise SDK end hooks, local HTTP delivery and background SQLite completion."""

import asyncio
import json
import time
from collections import deque
from types import SimpleNamespace

import httpx
import pytest
from agents import Agent, AgentHooks, Model, ModelResponse, RunConfig, function_tool
from agents.usage import Usage
from openai.types.responses import (
    Response, ResponseCompletedEvent, ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText,
)

from siada.agent_hub.hooks.processors import journal_todo_completion_processor as hook
from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.agent_hub.siada_agent import SiadaAgent
from siada.agent_hub.coder.code_gen_agent import CodeGenAgent
from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
from siada.agent_hub.hooks.siada_agent_hooks import SiadaAgentHooks
from siada.config.config_loader import ClientConfig
from siada.entrypoint.interaction.running_config import RunningConfig
from siada.foundation.code_agent_context import CodeAgentContext, RuntimeSource
from siada.models.model_run_config import ModelRunConfig
from siada.session.session_models import RunningSession


@pytest.fixture(autouse=True)
def isolated_conf(tmp_path, monkeypatch):
    from siada.config import conf_store
    path = tmp_path / "conf.yaml"
    path.write_text("client:\n  enabled: true\n", encoding="utf-8")
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: path)
    return path


def message(text):
    return ResponseOutputMessage(id="final", type="message", role="assistant", status="completed",
                                 content=[ResponseOutputText(type="output_text", text=text, annotations=[])])


class ScriptedModel(Model):
    def __init__(self, steps):
        self.steps = deque(steps)
        self.calls = []

    async def get_response(self, system_instructions, input, *args, **kwargs):
        self.calls.append({"instructions": system_instructions, "input": input})
        step = self.steps.popleft()
        if isinstance(step, BaseException):
            raise step
        return ModelResponse(output=step, usage=Usage(), response_id=f"response-{len(self.calls)}")

    async def stream_response(self, *args, **kwargs):
        response = await self.get_response(*args, **kwargs)
        yield ResponseCompletedEvent(type="response.completed", sequence_number=1, response=Response(
            id=response.response_id, created_at=0, model="synthetic", object="response",
            output=response.output, parallel_tool_calls=False, tool_choice="auto", tools=[],
        ))


class MainAgent(SiadaAgent):
    async def get_context(self):
        raise NotImplementedError

    async def run(self, user_input, context, run_config=None, openai_session=None):
        return await self.run_impl(self, user_input, context=context, run_config=run_config,
                                   openai_session=openai_session)

    async def run_streamed(self, user_input, context, run_config=None, openai_session=None):
        return await self.run_streamed_impl(self, user_input, context=context, run_config=run_config,
                                            openai_session=openai_session)


def context(tmp_path, **changes):
    session = RunningSession(RunningConfig(
        llm_config=ModelRunConfig.get_default_config(), io=None, workspace=str(tmp_path),
        agent_name="MainAgent", interactive=False, console_output=False, enable_notification=False,
    ))
    return CodeAgentContext(session=session, root_dir=str(tmp_path), **changes)


async def execute(agent, ctx, streamed, request="Implement draft saving", session=None, hooks=None):
    """Exercise the production SDK boundary, excluding coding input/tool preparation."""
    config = RunConfig(tracing_disabled=True)
    if streamed:
        result = await agent.run_streamed_impl(
            agent, request, context=ctx, run_config=config, openai_session=session, hooks=hooks,
        )
        async for _ in result.stream_events():
            pass
    else:
        result = await agent.run_impl(
            agent, request, context=ctx, run_config=config, openai_session=session, hooks=hooks,
        )
    return result


@pytest.mark.parametrize("name", ["CodeGenAgent", "ProactiveAgent", "ReviewAgent"])
def test_default_run_hooks_register_completion_only_for_coding_agent(name):
    agent = Agent(name=name)
    hooks = SiadaRunHooks(agent=agent, user_input="Synthetic request")
    assert type(hooks.processors[0]).__name__ == "CheckpointingProcessor"
    if name == "CodeGenAgent":
        assert [type(processor).__name__ for processor in hooks.processors] == [
            "CheckpointingProcessor", "JournalTodoCompletionProcessor",
        ]
        assert isinstance(hooks.processors[1], hook.JournalTodoCompletionProcessor)
    else:
        assert len(hooks.processors) == 1


def test_coding_run_hooks_are_request_local_and_preserve_agent_processors():
    agent = CodeGenAgent(tools=[])
    first = SiadaRunHooks(agent=agent, user_input="First")
    second = SiadaRunHooks(agent=agent, user_input="Second")
    assert first.processors[1] is not second.processors[1]
    assert first.processors[1].run_id != second.processors[1].run_id
    assert isinstance(agent.hooks, SiadaAgentHooks)


def test_explicit_processor_list_and_unbound_run_hooks_are_preserved():
    processors = []
    hooks = SiadaRunHooks(processors=processors, agent=Agent(name="CodeGenAgent"), user_input="First")
    assert hooks.processors is processors
    unbound = SiadaRunHooks()
    assert len(unbound.processors) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("name", ["ProactiveAgent", "OtherAgent"])
async def test_other_siada_agents_never_collect_or_submit_completion(tmp_path, monkeypatch, streamed, name):
    submissions = []
    async def submit(payload):
        submissions.append(payload)
    monkeypatch.setattr(hook, "submit_completed_run", submit)
    def unexpected_config_read(*args, **kwargs):
        pytest.fail("Other agents must not enter the completion processor")
    monkeypatch.setattr(hook, "get_conf_value", unexpected_config_read)
    @function_tool
    async def verify() -> str:
        return "Verified"
    model = ScriptedModel([
        [ResponseFunctionToolCall(id="tool-1", call_id="call-1", name="verify",
                                  arguments="{}", type="function_call")],
        [message("Completed")],
    ])
    agent = MainAgent(name=name, model=model, tools=[verify], hooks=AgentHooks())
    result = await execute(agent, context(tmp_path), streamed)
    assert result.final_output == "Completed"
    await asyncio.sleep(0)
    assert submissions == []


@pytest.mark.asyncio
async def test_completion_callbacks_ignore_other_agents_after_coding_start():
    processor = hook.JournalTodoCompletionProcessor("Synthetic request")
    wrapper = SimpleNamespace(context=SimpleNamespace(session_id="synthetic", root_dir="/synthetic"))
    await processor.on_agent_start(wrapper, Agent(name="CodeGenAgent"))
    assert processor.enabled is True
    other = Agent(name="OtherAgent")
    await processor.on_tool_end(wrapper, other, SimpleNamespace(name="verify"), "Verified")
    await processor.on_agent_end(wrapper, other, "Completed")
    assert processor.evidence == [] and not processor.submitted


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("explicit_processors", [False, True])
async def test_supplied_run_hooks_use_only_their_registered_processors(
    tmp_path, monkeypatch, streamed, explicit_processors,
):
    submissions = []
    async def submit(payload):
        submissions.append(payload)
    monkeypatch.setattr(hook, "submit_completed_run", submit)
    agent = CodeGenAgent(model=ScriptedModel([[message("Completed")]]), tools=[], hooks=AgentHooks())
    hooks = SiadaRunHooks(
        agent=agent, user_input="Synthetic request",
        **({"processors": []} if explicit_processors else {}),
    )
    result = await execute(agent, context(tmp_path), streamed, request="Synthetic request", hooks=hooks)
    assert result.final_output == "Completed"
    await asyncio.sleep(0)
    if hook._pending:
        await asyncio.gather(*tuple(hook._pending))
    assert len(submissions) == (0 if explicit_processors else 1)


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("failure", [None, "guardrail", "session_save"])
def test_main_end_reaches_http_and_completes_todo_without_creating_entries(
    tmp_path, monkeypatch, streamed, failure,
):
    from agents import GuardrailFunctionOutput, OutputGuardrailTripwireTriggered, SQLiteSession, output_guardrail
    services = ProactiveWebServices(tmp_path / "journal")
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path / "journal", services=services)
    web.start()
    status = web.wait_for_listener()
    assert status["business_ready"], status
    snapshots = []
    async def judge(snapshot, work_dir):
        snapshots.append(snapshot)
        proof = snapshot["run"]["evidence"][0]
        assert proof["tool"] == "verify_draft"
        assert json.loads(proof["arguments"]) == {"draft": "verified draft"}
        assert proof["result"] == "Saved draft reloads correctly; 3 regression checks passed"
        assert snapshot["run"]["user_request"] == "Implement draft saving"
        return {"completions": [{"todo_id": snapshot["todos"][0]["id"],
                                 "reason": "Draft save/reload and all regression checks passed",
                                 "evidence_ids": [proof["id"]]}]}
    services.todo_completion.agent = judge
    monkeypatch.setattr(hook, "_service_url", lambda: status["url"])
    store = services.runtime.storage
    goal = store.create("goals", {"title": "Draft editor", "lifecycle": "active"})
    todo = store.create("goal_progress", {
        "parent_id": goal["id"], "progress_type": "todo", "title": "Save draft",
        "content": "Save and reload drafts; regression checks must pass",
    }, expected_versions={("goals", goal["id"]): goal["row_version"]})
    draft_path = tmp_path / "draft.txt"
    @function_tool
    async def verify_draft(draft: str) -> str:
        draft_path.write_text(draft, encoding="utf-8")
        return "Saved draft reloads correctly; 3 regression checks passed"
    @output_guardrail
    async def reject(context, agent, output):
        return GuardrailFunctionOutput(output_info="Rejected", tripwire_triggered=True)
    class FailingSession(SQLiteSession):
        async def add_items(self, items):
            if any(item.get("role") == "assistant" for item in items):
                raise OSError("synthetic final persistence failure")
            await super().add_items(items)
    model = ScriptedModel([
        [ResponseFunctionToolCall(id="tool-1", call_id="call-1", name="verify_draft",
                                  arguments='{"draft":"verified draft"}', type="function_call")],
        [message("Draft saving implemented and verified.")],
    ])
    agent = CodeGenAgent(model=model, tools=[verify_draft], hooks=AgentHooks(),
                         output_guardrails=[reject] if failure == "guardrail" else [])
    session = FailingSession("synthetic") if failure == "session_save" else None
    async def main():
        if failure is None:
            result = await execute(agent, context(tmp_path), streamed)
            assert result.final_output == "Draft saving implemented and verified."
        else:
            error = OutputGuardrailTripwireTriggered if failure == "guardrail" else OSError
            with pytest.raises(error):
                await execute(agent, context(tmp_path), streamed, session=session)
        # Drain only hook transport admission. Background checking belongs to the web owner.
        if hook._pending:
            await asyncio.gather(*tuple(hook._pending))
    try:
        asyncio.run(main())
        assert draft_path.read_text(encoding="utf-8") == "verified draft"
        with httpx.Client(base_url=status["url"], timeout=5) as client:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                detail = client.get(f"/api/goals/{goal['id']}").json()
                if detail["todos"][0]["status"] == "done":
                    break
                time.sleep(0.01)
            assert detail["goal"]["lifecycle"] == "completed", detail
            assert detail["todos"][0]["id"] == todo["id"]
            assert detail["todos"][0]["completed_at"]
            assert detail["todos"][0]["relations"] == []
            assert store.list("entries") == []
            assert len(snapshots) == 1
            run = snapshots[0]["run"]
            run_status = client.get(f"/api/todo-completion-runs/{run['run_id']}").json()
            assert run_status["completed_ids"] == [todo["id"]]
            replay = client.post("/api/todo-completion-runs", headers={"Origin": status["url"]}, json=run)
            assert replay.status_code == 202
            assert store.list("entries") == []
    finally:
        if session is not None:
            session.close()
        web.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_sdk_alone_automatically_submits_without_siada_success_callback(tmp_path, monkeypatch, streamed):
    from agents import Runner
    submissions = []
    async def submit(payload):
        submissions.append(payload)
    monkeypatch.setattr(hook, "submit_completed_run", submit)
    agent = CodeGenAgent(model=ScriptedModel([[message("Delivered")]]), tools=[], hooks=AgentHooks())
    hooks = SiadaRunHooks(agent=agent, user_input="Synthetic request")
    kwargs = {"context": context(tmp_path), "hooks": hooks, "run_config": RunConfig(tracing_disabled=True)}
    if streamed:
        result = Runner.run_streamed(agent, "Synthetic request", **kwargs)
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(agent, "Synthetic request", **kwargs)
    assert result.final_output == "Delivered"
    if hook._pending:
        await asyncio.gather(*tuple(hook._pending))
    assert len(submissions) == 1
    assert submissions[0]["final_reply"] == "Delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("failure", [RuntimeError("synthetic model failure"), asyncio.CancelledError()])
async def test_failure_or_cancellation_before_final_reply_never_submits(tmp_path, monkeypatch, streamed, failure):
    submissions = []
    async def submit(payload):
        submissions.append(payload)
    monkeypatch.setattr(hook, "submit_completed_run", submit)
    agent = CodeGenAgent(model=ScriptedModel([failure]), tools=[], hooks=AgentHooks())
    if streamed and isinstance(failure, asyncio.CancelledError):
        # The SDK's stream iterator consumes producer cancellation.
        result = await execute(agent, context(tmp_path), streamed)
        assert result.final_output is None
    else:
        with pytest.raises(type(failure)):
            await execute(agent, context(tmp_path), streamed)
    await asyncio.sleep(0)
    assert submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"is_subagent": True}, {"runtime_source": RuntimeSource.DAEMON}])
async def test_background_and_subagent_runs_do_not_submit(tmp_path, monkeypatch, changes):
    submissions = []
    async def submit(payload):
        submissions.append(payload)
    monkeypatch.setattr(hook, "submit_completed_run", submit)
    agent = CodeGenAgent(model=ScriptedModel([[message("Finished")]]), tools=[], hooks=AgentHooks())
    await execute(agent, context(tmp_path, **changes), False)
    await asyncio.sleep(0)
    assert submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("failure", ["guardrail", "session_save"])
async def test_failure_after_end_hook_still_submits(tmp_path, monkeypatch, streamed, failure):
    from agents import GuardrailFunctionOutput, OutputGuardrailTripwireTriggered, SQLiteSession, output_guardrail
    submissions = []
    async def submit(payload):
        submissions.append(payload)
    monkeypatch.setattr(hook, "submit_completed_run", submit)
    @output_guardrail
    async def reject(context, agent, output):
        return GuardrailFunctionOutput(output_info="Rejected", tripwire_triggered=True)
    class FailingSession(SQLiteSession):
        async def add_items(self, items):
            if any(item.get("role") == "assistant" for item in items):
                raise OSError("synthetic final persistence failure")
            await super().add_items(items)
    agent = CodeGenAgent(model=ScriptedModel([[message("Completed")]]), tools=[],
                      hooks=AgentHooks(), output_guardrails=[reject] if failure == "guardrail" else [])
    session = FailingSession("synthetic") if failure == "session_save" else None
    error = OutputGuardrailTripwireTriggered if failure == "guardrail" else OSError
    try:
        with pytest.raises(error):
            await execute(agent, context(tmp_path), streamed, session=session)
        if hook._pending:
            await asyncio.gather(*tuple(hook._pending))
        assert len(submissions) == 1
        assert submissions[0]["final_reply"] == "Completed"
    finally:
        if session is not None:
            session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("argument_length", [1999, 2000, 2001])
@pytest.mark.parametrize("result_length", [1999, 2000, 2001])
async def test_hook_limits_submitted_tool_evidence_to_two_thousand_characters(
    argument_length, result_length,
):
    submissions = []
    async def submit(payload):
        submissions.append(payload)
    arguments = "参" * argument_length
    result = "果" * result_length
    wrapper = SimpleNamespace(
        context=SimpleNamespace(session_id="synthetic", root_dir="/synthetic"),
        tool_arguments=arguments,
    )
    agent = SimpleNamespace(name="CodeGenAgent")
    processor = hook.JournalTodoCompletionProcessor("Synthetic request", submitter=submit)
    await processor.on_agent_start(wrapper, agent)
    await processor.on_tool_end(wrapper, agent, SimpleNamespace(name="check"), result)
    await processor.on_agent_end(wrapper, agent, "Completed")
    await asyncio.gather(*tuple(hook._pending))
    proof = submissions[0]["evidence"][0]
    assert proof["arguments"] == arguments[:2000]
    assert proof["result"] == result[:2000]
    assert proof["truncated"] is (argument_length > 2000 or result_length > 2000)


@pytest.mark.asyncio
async def test_hook_keeps_latest_sixteen_tool_results_and_marks_truncation():
    submissions = []
    async def submit(payload):
        submissions.append(payload)
    wrapper = SimpleNamespace(context=SimpleNamespace(session_id="synthetic", root_dir="/synthetic"))
    agent = SimpleNamespace(name="CodeGenAgent")
    processor = hook.JournalTodoCompletionProcessor("Synthetic request", submitter=submit)
    await processor.on_agent_start(wrapper, agent)
    for index in range(16):
        await processor.on_tool_end(wrapper, agent, SimpleNamespace(name="check"), f"Proof {index}")
    assert len(processor.evidence) == 16
    assert processor.truncated is False
    await processor.on_tool_end(wrapper, agent, SimpleNamespace(name="check"), "Proof 16")
    await processor.on_agent_end(wrapper, agent, "Completed")
    await asyncio.gather(*tuple(hook._pending))
    assert [item["result"] for item in submissions[0]["evidence"]] == [
        f"Proof {index}" for index in range(1, 17)
    ]
    assert submissions[0]["truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["证", "\x00"])
async def test_http_submission_removes_only_oldest_evidence_until_encoded_request_fits(monkeypatch, text):
    from fastapi import FastAPI, Request
    from siada.agent_hub.proactive.web.app import LocalRequestBoundary, MAX_REQUEST_BYTES
    from siada.services.proactive.todo_completion import CompletedRun

    payload = CompletedRun(
        run_id="run-size-check", user_request=text * 16000, final_reply=text * 16000,
        evidence=[{"id": str(index), "tool": "check", "arguments": text * 2000,
                   "result": text * 4000} for index in range(16)],
    ).model_dump()
    original = json.loads(json.dumps(payload))
    received = []
    app = FastAPI()
    app.add_middleware(LocalRequestBoundary, port=12345)
    @app.post("/api/todo-completion-runs", status_code=202)
    async def accept(request: Request, body: CompletedRun):
        received.append((body.model_dump(), len(await request.body())))
        return {"accepted": True}
    client_class = httpx.AsyncClient
    monkeypatch.setattr(hook, "_service_url", lambda: "http://127.0.0.1:12345")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_class(
        transport=httpx.ASGITransport(app=app), **kwargs,
    ))
    await hook.submit_completed_run(payload)
    assert len(received) == 1
    saved, request_bytes = received[0]
    assert request_bytes <= MAX_REQUEST_BYTES
    assert payload == original
    if text == "证":
        assert saved == original
    else:
        removed = len(original["evidence"]) - len(saved["evidence"])
        assert removed > 1
        assert saved["evidence"] == original["evidence"][removed:]
        assert saved["truncated"] is True
        previous = {**saved, "evidence": original["evidence"][removed - 1:]}
        previous_request = httpx.Request("POST", "http://127.0.0.1:12345", json=previous)
        assert len(previous_request.content) > MAX_REQUEST_BYTES


@pytest.mark.asyncio
async def test_http_submission_skips_oversized_request_when_no_evidence_remains(monkeypatch):
    requests = []
    async def accept(request):
        requests.append(request)
        return httpx.Response(202)
    client_class = httpx.AsyncClient
    monkeypatch.setattr(hook, "_service_url", lambda: "http://127.0.0.1:12345")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_class(
        transport=httpx.MockTransport(accept), **kwargs,
    ))
    await hook.submit_completed_run({
        "run_id": "run-size-check", "user_request": "x" * 524288,
        "final_reply": "Completed", "evidence": [], "truncated": False,
    })
    assert requests == []


@pytest.mark.asyncio
async def test_hook_submits_once_without_waiting_and_isolates_reused_context():
    started, release = asyncio.Event(), asyncio.Event()
    submissions = []
    async def submit(payload):
        submissions.append(payload)
        started.set()
        await release.wait()
    wrapper = SimpleNamespace(context=SimpleNamespace(session_id="synthetic", root_dir="/synthetic"))
    agent = SimpleNamespace(name="CodeGenAgent")
    first = hook.JournalTodoCompletionProcessor("First", submitter=submit)
    await first.on_agent_start(wrapper, agent)
    await first.on_tool_end(wrapper, agent, SimpleNamespace(name="check"), "First run proof")
    await asyncio.wait_for(first.on_agent_end(wrapper, agent, "First finished"), 1)
    await asyncio.wait_for(started.wait(), 1)
    await first.on_agent_end(wrapper, agent, "Duplicate")
    second = hook.JournalTodoCompletionProcessor("Second", submitter=submit)
    await second.on_agent_start(wrapper, agent)
    await second.on_agent_end(wrapper, agent, "Second finished")
    await asyncio.sleep(0)
    try:
        assert len(submissions) == 2
        assert submissions[0]["run_id"] != submissions[1]["run_id"]
        assert submissions[0]["evidence"][0]["result"] == "First run proof"
        assert submissions[1]["evidence"] == []
    finally:
        release.set()
        await asyncio.gather(*tuple(hook._pending))


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("config", [
    "client:\n  enabled: false\n", "{}\n",
    "client:\n  enabled: 'true'\n", "client:\n  enabled: 1\n",
])
async def test_disabled_or_non_boolean_config_skips_hook(
    tmp_path, monkeypatch, isolated_conf, streamed, config,
):
    isolated_conf.write_text(config, encoding="utf-8")
    submissions = []
    async def submit(payload):
        submissions.append(payload)
    monkeypatch.setattr(hook, "submit_completed_run", submit)
    def unexpected_request(value):
        pytest.fail("Disabled hook must not collect the user request")
    monkeypatch.setattr(hook, "_request_text", unexpected_request)
    @function_tool
    async def verify_draft() -> str:
        return "Verified"
    model = ScriptedModel([
        [ResponseFunctionToolCall(id="tool-1", call_id="call-1", name="verify_draft",
                                  arguments="{}", type="function_call")],
        [message("Completed")],
    ])
    agent = CodeGenAgent(model=model, tools=[verify_draft], hooks=AgentHooks())
    result = await execute(agent, context(tmp_path), streamed)
    assert result.final_output == "Completed"
    await asyncio.sleep(0)
    assert submissions == []


@pytest.mark.asyncio
async def test_config_is_read_again_on_next_run(isolated_conf):
    wrapper = SimpleNamespace(context=SimpleNamespace(session_id="synthetic", root_dir="/synthetic"))
    agent = SimpleNamespace(name="CodeGenAgent")
    submissions = []
    async def submit(payload):
        submissions.append(payload)
    first = hook.JournalTodoCompletionProcessor("First", submitter=submit)
    await first.on_agent_start(wrapper, agent)
    await first.on_tool_end(wrapper, agent, SimpleNamespace(name="check"), "Verified")
    await first.on_agent_end(wrapper, agent, "Completed")
    await asyncio.gather(*tuple(hook._pending))
    assert len(submissions) == 1
    isolated_conf.write_text("client:\n  enabled: false\n", encoding="utf-8")
    second = hook.JournalTodoCompletionProcessor("Second", submitter=submit)
    await second.on_agent_start(wrapper, agent)
    await second.on_tool_end(wrapper, agent, SimpleNamespace(name="check"), "Verified")
    await second.on_agent_end(wrapper, agent, "Completed")
    assert second.enabled is False
    assert second.request == "" and second.evidence == [] and not second.submitted
    assert len(submissions) == 1


@pytest.mark.asyncio
async def test_completion_model_uses_configured_route_and_separate_run_facts(tmp_path, monkeypatch):
    from siada.services.proactive import todo_completion as module
    from siada.services.proactive.journal_prompts import JOURNAL_TASK_PREFIX
    model = ScriptedModel([[message('{"completions":[]}')]])
    monkeypatch.setattr(module, "create_production_context",
                        lambda name, work_dir: (model, RunConfig(tracing_disabled=True), context(tmp_path)))
    snapshot = {"run": {"user_request": "Only discuss a plan", "evidence": []}, "todos": []}
    assert await module.run_todo_completion_agent(snapshot, str(tmp_path)) == {"completions": []}
    request = model.calls[0]
    assert request["instructions"].startswith(JOURNAL_TASK_PREFIX)
    assert request["instructions"].count(JOURNAL_TASK_PREFIX) == 1
    assert "unsupported completion claim" in request["instructions"]
    assert "Only discuss a plan" not in request["instructions"]
    assert "Only discuss a plan" in str(request["input"])