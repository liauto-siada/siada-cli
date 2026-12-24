"""Offline wire server: production agent control and actual SDK model boundaries."""

import asyncio
import copy
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from agents import Agent, RunConfig, function_tool
from agents.models.interface import Model, ModelProvider
from openai.types.responses import (
    Response, ResponseCompletedEvent, ResponseFunctionToolCall,
    ResponseOutputMessage, ResponseOutputText,
)
import siada
from siada.entrypoint.interaction.running_config import RunningConfig
from siada.foundation.code_agent_context import CodeAgentContext
from siada.models.model_run_config import ModelRunConfig
from siada.models.model_base_config import ModelBaseConfig
from siada.session.session_models import RunningSession
from siada.services.file_session import FileSession
from siada.services.session_storage import write_json
from siada.services.agent_control import get_agent_control, close_agent_control
from siada.services.agent_protocol import dispatch_agent_request
from siada.tools.agent import run_subtask as module

ROOT = "managed-sdk-root"
directory = Path(os.environ["MANAGED_FIXTURE_DIR"])
expected_package = os.environ.get("MANAGED_INSTALLED_ROOT")
if expected_package and not Path(siada.__file__).resolve().is_relative_to(Path(expected_package).resolve()):
    raise RuntimeError("Fixture imported checkout instead of installed package")


def notify(method, params):
    print(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}), flush=True)


def lifecycle(**params):
    notify("session/update", {"reason": "lifecycle_event", **params})


def answer(text):
    identity = uuid4().hex
    lifecycle(type="message_start", message_type="answer", message_id=identity)
    lifecycle(type="content_delta", delta=text, stream_start_id=identity, is_final=True, stream_end=True)
    lifecycle(type="message_end", message_type="answer", message_id=identity)


@function_tool
async def noop() -> str:
    await asyncio.sleep(0.08)
    return "Offline tool completed"


class OfflineModel(Model):
    def __init__(self, name, audit, audit_lock):
        self.model = name
        self.audit = audit
        self.audit_lock = audit_lock

    async def get_response(self, *args, **kwargs):
        raise AssertionError("Streaming required")

    async def stream_response(self, system_instructions, input, *args, **kwargs):
        text = json.dumps(input)
        actor = "A" if "Agent A" in text else "B"
        async with self.audit_lock:
            self.audit.append({"actor": actor, "model": self.model, "input": copy.deepcopy(input)})
            await asyncio.to_thread(write_json, directory / "audit.json", self.audit)
        if actor == "B":
            await asyncio.Event().wait()
        await asyncio.sleep(0.08)
        finished = "finish work" in text or "fresh followup" in text
        identity = uuid4().hex
        output = [ResponseOutputMessage(
            id=identity, type="message", role="assistant", status="completed",
            content=[ResponseOutputText(
                type="output_text", text=f"Agent {actor} | {self.model} | finished", annotations=[],
            )],
        )] if finished else [ResponseFunctionToolCall(
            id=identity, type="function_call", call_id=identity, name="noop", arguments="{}",
        )]
        yield ResponseCompletedEvent(
            type="response.completed", sequence_number=0,
            response=Response(
                id=identity, created_at=0, model=self.model, object="response", output=output,
                parallel_tool_calls=False, tool_choice="auto", tools=[],
            ),
        )


class OfflineProvider(ModelProvider):
    def __init__(self):
        self.audit = []
        self.lock = asyncio.Lock()

    def get_model(self, model_name):
        return OfflineModel(model_name, self.audit, self.lock)


async def main():
    directory.mkdir(parents=True, exist_ok=True)
    provider = OfflineProvider()
    import siada.models.model_base_config as catalog
    import siada.models.model_run_config as run_models
    specs = {
        "gpt-5": ModelBaseConfig("gpt-5", 200000, supports_images=True),
        "gpt-4o": ModelBaseConfig("gpt-4o", 100000, supports_images=True),
    }
    catalog.get_model_config = specs.get
    run_models.get_model_config = specs.get
    llm = ModelRunConfig("gpt-5")
    llm.provider = "default"
    session = RunningSession(RunningConfig(
        llm, Mock(), str(directory), "coder", tracing_disabled=True, memory_enabled=False,
    ), session_id=ROOT)
    session.state.openai_session = FileSession(ROOT, directory / "sessions")
    context = CodeAgentContext(
        session=session, bound_session_id=ROOT, root_session_id=ROOT, root_dir=str(directory),
    )
    control = get_agent_control(ROOT)
    control.bind_root(context)
    control.sender = notify
    module.SubTaskAgent = lambda **kwargs: Agent(
        name="child", tools=[noop], instructions=kwargs.get("fork_instructions") or "Offline child",
    )
    module.build_sub_agent_run_config = lambda context, model=None, **kwargs: RunConfig(
        model=model or context.model_run_config.model_name, model_provider=provider, tracing_disabled=True,
    )
    import siada.services.sub_agent_run_config as configuration
    configuration.resolve_sub_agent_llm_config = lambda context: context.model_run_config
    import siada.tools.agent.subagent_persistence as persistence
    persistence.subagents_dir = lambda *args: directory / "legacy"
    pending_tasks = set()
    delay_marker = directory / "resume-delay-consumed.json"
    first_resume_delay = (
        float(os.environ.get("MANAGED_DELAY_FIRST_RESUME", "0"))
        if not delay_marker.exists() else 0
    )
    shown_notices = set()
    from siada.tools.agent.subagent_async import register_session_wakeup
    def show_notices():
        for notice in context.hook_pending_contexts:
            if notice not in shown_notices:
                shown_notices.add(notice)
                answer("Root received: " + notice)
    register_session_wakeup(ROOT, show_notices)
    notify("session/update", {"reason": "banner_info", "content": json.dumps({
        "version": siada.__version__, "working_dir": str(directory), "agent": "coder",
        "provider": "offline", "model": "gpt-5", "session_id": ROOT,
        "slash_commands": [
            {"name": "agents", "description": "Switch agent"},
            {"name": "model", "description": "Change current agent model"},
        ],
    })})

    async def delegate():
        lifecycle(type="processing_started", animation_control="start")
        for name in ("Agent A", "Agent B"):
            task = asyncio.create_task(module.run_subtask_impl(
                name, context, RunConfig(model="gpt-5", model_provider=provider, tracing_disabled=True),
                display_name=name,
            ))
            pending_tasks.add(task)
            task.add_done_callback(pending_tasks.discard)
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        await asyncio.sleep(0.25)
        answer("Root delegated two agents")
        lifecycle(type="input_ready", animation_control="stop")

    lines = []
    async def delayed_response(params, response, delay):
        await asyncio.sleep(delay)
        notify("context/agentResponse", {
            "rootId": ROOT, "requestId": params["requestId"], **response,
        })

    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            if line.strip() == "<<<SIADA_MSG_START>>>":
                lines = []
                continue
            if line.strip() != "<<<SIADA_MSG_END>>>":
                lines.append(line)
                continue
            message = json.loads("".join(lines))
            if message.get("method") == "agent/control":
                params = message["params"]
                try:
                    result = await dispatch_agent_request(context, params)
                    response = {"result": result}
                except Exception as error:
                    response = {"error": str(error)}
                if first_resume_delay and params.get("action") == "resume":
                    # Delay a reply while the SDK agents and wire reader stay live.
                    await asyncio.to_thread(write_json, delay_marker, {"used": True})
                    task = asyncio.create_task(delayed_response(params, response, first_resume_delay))
                    first_resume_delay = 0
                    pending_tasks.add(task)
                    task.add_done_callback(pending_tasks.discard)
                else:
                    notify("context/agentResponse", {
                        "rootId": ROOT, "requestId": params["requestId"], **response,
                    })
                show_notices()
            elif message.get("method") == "session/pullHistory":
                notify("session/pullHistoryDone", {})
            elif message.get("prompt") == "create agents":
                await delegate()
    finally:
        await close_agent_control(ROOT)
        for task in pending_tasks:
            task.cancel()
        await asyncio.gather(*pending_tasks, return_exceptions=True)


asyncio.run(main())