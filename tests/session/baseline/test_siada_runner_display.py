"""Characterize the current display processor through SiadaRunner, without an exporter."""

import asyncio
import copy
import json
import os
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from agents import RunConfig, function_tool, set_trace_processors
from agents.tracing import generation_span

from siada.agent_hub.hooks.agent_processors.context_track_processor import ContextTrackProcessor
from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
from siada.agent_hub.siada_agent import SiadaAgent
from siada.services.model_wrapper import ModelWrapper
from siada.services.siada_runner import SiadaRunner


@pytest.fixture
def progress():
    from siada.entrypoint.interaction.console_progress import ConsoleProgressPresenter
    from siada.foundation.execution_progress import execution_progress_scope
    with ConsoleProgressPresenter() as presenter, execution_progress_scope(presenter.channel):
        yield presenter


class ReplayAgent(SiadaAgent):
    async def get_context(self):
        return None

    async def run(self, user_input, context, run_config=None, openai_session=None):
        return await self.run_impl(
            self, user_input, context, hooks=SiadaRunHooks(processors=[]),
            run_config=run_config, openai_session=openai_session,
        )

    async def run_streamed(self, user_input, context, run_config=None, openai_session=None):
        return await self.run_streamed_impl(
            self, user_input, context, hooks=SiadaRunHooks(processors=[]),
            run_config=run_config, openai_session=openai_session,
        )


def normalize_display(text):
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    text = re.sub(r"trace_[0-9a-f]+", "trace_ID", text)
    text = re.sub(r"\d{2}:\d{2}:\d{2}", "TIME", text)
    return re.sub(r"Duration: [0-9.]+s", "Duration: DURATION", text)


def stream_event_snapshot(event):
    """Preserve deterministic raw deltas and item contents for baseline comparison."""
    def payload(value):
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        return copy.deepcopy(value) if isinstance(value, dict) else None
    return {
        "type": event.type, "name": getattr(event, "name", None),
        "data": payload(getattr(event, "data", None)),
        "item": payload(getattr(getattr(event, "item", None), "raw_item", None)),
        "agent_name": getattr(getattr(event, "new_agent", None), "name", None),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("console", [False, True])
async def test_real_processor_preserves_requests_tools_result_and_display(
    baseline, monkeypatch, capsys, stream, console, progress,
):
    """The processor is real; only external setup and the model are scripted."""
    import siada.foundation.constants as constants
    import siada.services.effective_context_session as effective
    monkeypatch.setattr(constants, "SIADA_HOME", baseline.root / "home")
    monkeypatch.setattr(effective, "configure_effective_run", AsyncMock(
        side_effect=lambda session, config, **kwargs: (session, config)))
    session = baseline.session()
    session.siada_config.console_output = console
    session.siada_config.tracing_disabled = False
    context = baseline.context(session)
    calls = []
    telemetry_events = []
    from types import SimpleNamespace
    from siada.session.session_manager import RunningSessionManager
    import siada.session.session_manager as sessions_module
    monkeypatch.setattr(sessions_module, "telemetry", SimpleNamespace(
        captureConversation=lambda **values: telemetry_events.append({"type": "conversation_turn", **copy.deepcopy(values)}),
        captureConversationEvent=lambda **values: telemetry_events.append({"type": "conversation_event", **copy.deepcopy(values)}),
    ))
    monkeypatch.setattr("siada.services.agent_loader.get_agent_class_path", lambda name: "synthetic")

    class TelemetryAgent:
        name = "baseline-agent"

        async def get_system_prompt(self, context):
            return "baseline system"

    monkeypatch.setattr("siada.services.agent_loader.import_agent_class", lambda path: TelemetryAgent)
    session.openai_session.on_items_added = RunningSessionManager._create_telemetry_hook(session, session.siada_config)
    from siada.foundation import eval_observer
    monkeypatch.setattr(eval_observer, "_get_factory", lambda: None)

    @function_tool
    def record(note: str) -> str:
        """Record one deterministic invocation."""
        calls.append(note)
        return f"result:{note}"

    model = baseline.model(session, [
        [baseline.call("call-display", "record", {"note": "one"})],
        [baseline.text("display final")],
    ])
    original_response = model.get_response
    original_stream = model.stream_response

    async def response(system_instructions, input, *args, **kwargs):
        with generation_span(model="baseline-model", input=copy.deepcopy(input)) as span:
            result = await original_response(system_instructions, input, *args, **kwargs)
            span.span_data.output = [item.model_dump() for item in result.output]
            span.span_data.usage = {"total_input_tokens": 120, "output_tokens": 30, "total_tokens": 150}
            return result

    async def streamed(system_instructions, input, *args, **kwargs):
        with generation_span(model="baseline-model", input=copy.deepcopy(input)) as span:
            async for event in original_stream(system_instructions, input, *args, **kwargs):
                if event.type == "response.completed":
                    span.span_data.output = [item.model_dump() for item in event.response.output]
                    span.span_data.usage = {"total_input_tokens": 120, "output_tokens": 30, "total_tokens": 150}
                yield event

    monkeypatch.setattr(model, "get_response", response)
    monkeypatch.setattr(model, "stream_response", streamed)
    agent = ReplayAgent(
        name="CodeGenAgent", instructions="# Baseline\nUse the supplied tools.",
        model=ModelWrapper(model), tools=[record], hooks=ContextTrackProcessor(),
    )
    config = RunConfig(tracing_disabled=False)
    monkeypatch.setattr(SiadaRunner, "get_agent", AsyncMock(return_value=agent))
    monkeypatch.setattr(SiadaRunner, "build_context", AsyncMock(return_value=(context, config, session.openai_session)))
    try:
        result = await SiadaRunner.run_agent(
            "CodeGenAgent", "start", workspace=session.siada_config.workspace,
            session=session, stream=stream,
        )
        events = [event async for event in result.stream_events()] if stream else []
        await asyncio.sleep(0)
        progress.flush()
        stdout, stderr = capsys.readouterr()
        assert calls == ["one"]
        assert result.final_output == "display final"
        history = await session.openai_session.get_items()
        assert model.requests[-1]["input"] == history[:-1]
        assert len(history) == 4
        assert session.openai_session.on_items_added is None
        assert telemetry_events == []
        assert stderr == ""
        if console:
            assert stdout.count("MODEL CALL ") == 2
            assert stdout.count("TOOL CALL ") == 1
            assert stdout.count("display final") == 1
        else:
            assert stdout == ""
        log_path = next((baseline.root / "home" / "logs").glob("agent_trace-*.log"))
        log_text = log_path.read_text(encoding="utf-8")
        assert log_text.count("MODEL CALL ") == 2
        assert log_text.count("TOOL CALL ") == 1
        artifact = {
            "requests": model.requests, "history": history, "calls": calls,
            "output": result.final_output, "usage": result.context_wrapper.usage.total_tokens,
            "events": [stream_event_snapshot(event) for event in events],
            "stdout": normalize_display(stdout), "stderr": stderr,
            "file_log": normalize_display(log_text),
            "telemetry": [
                {**event, **({"repo_id": event["repo_id"].replace(str(baseline.root), "TMP")}
                             if "repo_id" in event else {})}
                for event in telemetry_events
            ],
        }
        directory = os.getenv("SIADA_DISPLAY_CAPTURE_DIR")
        if directory:
            target = Path(directory)
            target.mkdir(parents=True, exist_ok=True)
            (target / f"display-{stream}-{console}.json").write_text(
                json.dumps(artifact, ensure_ascii=False, indent=2, default=str), encoding="utf-8",
            )
    finally:
        set_trace_processors([])


@pytest.mark.asyncio
async def test_concurrent_real_processors_keep_display_and_file_routes(baseline, monkeypatch, capsys, progress):
    """Two live SDK traces keep the processors that registered each invocation."""
    from siada.foundation import eval_observer
    from siada.agent_hub.coder.tracing.logger_tracing_processor import LoggerTracingProcessor
    import siada.services.effective_context_session as effective
    monkeypatch.setattr(effective, "configure_effective_run", AsyncMock(
        side_effect=lambda session, config, **kwargs: (session, config)))
    monkeypatch.setattr(eval_observer, "_get_factory", lambda: None)
    releases = asyncio.Event()
    entered = [asyncio.Event(), asyncio.Event()]
    sessions = [baseline.session(f"concurrent-{index}", baseline.workspace(f"workspace-{index}")) for index in range(2)]
    agents = []
    logs = [baseline.root / f"display-{index}.log" for index in range(2)]
    for index, session in enumerate(sessions):
        session.siada_config.console_output = index == 0
        model = baseline.model(session, [[baseline.text(f"unique-output-{index}")]])
        original = model.get_response

        async def delayed(system_instructions, input, *args, _index=index, _original=original, **kwargs):
            with generation_span(model=f"model-{_index}", input=input) as span:
                entered[_index].set()
                await releases.wait()
                result = await _original(system_instructions, input, *args, **kwargs)
                span.span_data.output = [item.model_dump() for item in result.output]
                return result

        model.get_response = delayed
        agents.append(ReplayAgent(name=f"concurrent-{index}", instructions="system", model=model))

    async def agent_for(name):
        return agents[int(name.rsplit("-", 1)[-1])]

    async def context_for(agent, workspace, session, **kwargs):
        return baseline.context(session), RunConfig(tracing_disabled=False), session.openai_session

    monkeypatch.setattr(SiadaRunner, "get_agent", agent_for)
    monkeypatch.setattr(SiadaRunner, "build_context", context_for)

    def logger_for(**kwargs):
        index = 0 if kwargs["console_output"] else 1
        return LoggerTracingProcessor(console_output=kwargs["console_output"], output_file=str(logs[index]))

    monkeypatch.setattr("siada.services.siada_runner.create_detailed_logger", logger_for)
    tasks = [asyncio.create_task(SiadaRunner.run_agent(
        agent.name, f"input-{index}", session=sessions[index], stream=False,
    )) for index, agent in enumerate(agents)]
    try:
        for event in entered:
            await asyncio.wait_for(event.wait(), 2)
        releases.set()
        results = await asyncio.gather(*tasks)
        assert [result.final_output for result in results] == ["unique-output-0", "unique-output-1"]
        progress.flush()
        stdout, stderr = capsys.readouterr()
        assert "unique-output-0" in stdout and "unique-output-1" not in stdout
        assert stderr == ""
        for index, log in enumerate(logs):
            body = log.read_text()
            assert f"unique-output-{index}" in body
            assert f"unique-output-{1 - index}" not in body
    finally:
        releases.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        set_trace_processors([])


def test_dispatcher_flush_and_shutdown_preserve_original_display_lifecycle():
    from unittest.mock import Mock
    from siada.agent_hub.coder.tracing.processor_dispatcher import RunProcessorDispatcher
    first, second = Mock(), Mock()
    dispatcher = RunProcessorDispatcher()
    dispatcher.fallback = first
    dispatcher.traces = {"first": first, "also-first": first, "second": second}
    dispatcher.force_flush()
    first.force_flush.assert_called_once_with()
    second.force_flush.assert_called_once_with()
    dispatcher.shutdown()
    first.shutdown.assert_called_once_with()
    second.shutdown.assert_called_once_with()
    assert not dispatcher.traces