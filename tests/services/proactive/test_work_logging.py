"""Real SDK transcripts, isolated run state and daily retention without model services."""

import asyncio
import logging
import time
from types import SimpleNamespace
from datetime import datetime, timedelta

import pytest
from agents import Agent, ModelResponse, RunConfig, Runner
from agents.usage import Usage

from siada.foundation.log_context import log_scope
from siada.services.proactive import work_logging
from siada.services.proactive.work_logging import (
    ProactiveWorkFileHandler, WORK_LOG_FILENAME, proactive_work_log,
)
from tests.services.proactive.test_production_agent import DatabaseModel


def test_daily_rollover_keeps_at_most_thirty_calendar_days(work_log_directory, monkeypatch):
    clock = [time.time()]
    class ClockDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock[0], tz=tz)
    monkeypatch.setattr(work_logging, "datetime", ClockDateTime)
    handler = ProactiveWorkFileHandler(work_log_directory)
    monkeypatch.setattr(handler, "_get_current_time", lambda: int(clock[0]))
    handler.setFormatter(logging.Formatter("%(message)s"))
    try:
        for day in range(35):
            handler.handle(logging.LogRecord("work-test", logging.INFO, __file__, 0, f"day-{day}", (), None))
            if day < 34:
                clock[0] += 24 * 60 * 60
        files = list(work_log_directory.glob(f"{WORK_LOG_FILENAME}*"))
        assert len(files) <= 30
        assert (work_log_directory / WORK_LOG_FILENAME).read_text().strip() == "day-34"
        cutoff = ClockDateTime.now().date() - timedelta(days=29)
        for path in files:
            if path.name != WORK_LOG_FILENAME:
                assert datetime.strptime(path.name.removeprefix(WORK_LOG_FILENAME + "."), "%Y-%m-%d").date() >= cutoff
        assert "day-0" not in "".join(p.read_text() for p in files)
    finally:
        handler.close()


def test_first_write_cleans_expired_logs_after_an_idle_restart(work_log_directory):
    work_log_directory.mkdir()
    today = datetime.now().date()
    expired = work_log_directory / f"{WORK_LOG_FILENAME}.{today - timedelta(days=30)}"
    retained = work_log_directory / f"{WORK_LOG_FILENAME}.{today - timedelta(days=29)}"
    unrelated = work_log_directory / "agent_trace-20000101.log"
    for path in (expired, retained, unrelated):
        path.write_text("previous log", encoding="utf-8")
    handler = ProactiveWorkFileHandler(work_log_directory)
    try:
        handler.handle(logging.LogRecord("work-test", logging.INFO, __file__, 0, "today", (), None))
        assert not expired.exists()
        assert retained.exists() and unrelated.exists()
        assert (work_log_directory / WORK_LOG_FILENAME).is_file()
    finally:
        handler.close()


@pytest.mark.asyncio
async def test_sdk_model_failure_is_logged_and_trace_state_is_closed(work_log_directory):
    class FailingModel(DatabaseModel):
        async def get_response(self, *args, **kwargs):
            raise RuntimeError("synthetic model failure")

    with log_scope(request_id="failed-request", agent_run_id="failed-run"):
        with pytest.raises(RuntimeError, match="synthetic model failure"):
            async with proactive_work_log({"strategy": "TopicStrategy"}, "synthetic-model") as hooks:
                await Runner.run(Agent(name="ApplicationDataUpdate", model=FailingModel()),
                                 "test input", hooks=hooks, run_config=RunConfig(tracing_disabled=True))
    transcript = (work_log_directory / WORK_LOG_FILENAME).read_text()
    assert "requestId=failed-request" in transcript and "agentRunId=failed-run" in transcript
    assert "synthetic model failure" in transcript and "TRACE ENDED" in transcript
    assert "Model Calls: 1" in transcript
    assert hooks.processor.trace_states == {}


@pytest.mark.asyncio
async def test_sdk_cancellation_is_logged_and_trace_state_is_closed(work_log_directory):
    started = asyncio.Event()
    class WaitingModel(DatabaseModel):
        async def get_response(self, *args, **kwargs):
            started.set()
            await asyncio.Event().wait()

    observed = []
    async def run():
        async with proactive_work_log({"strategy": "GoalStrategy"}, "synthetic-model") as hooks:
            observed.append(hooks)
            await Runner.run(Agent(name="ApplicationDataUpdate", model=WaitingModel()),
                             "test input", hooks=hooks, run_config=RunConfig(tracing_disabled=True))
    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    transcript = (work_log_directory / WORK_LOG_FILENAME).read_text()
    assert "CancelledError" in transcript and "TRACE ENDED" in transcript
    assert observed[0].processor.trace_states == {}


@pytest.mark.asyncio
async def test_native_patch_calls_keep_ids_inputs_and_failures_in_real_sdk(work_log_directory, tmp_path):
    from openai.types.responses import ResponseApplyPatchToolCall
    from siada.tools.coder.native_file_tools import create_native_apply_patch_tool

    class PatchModel(DatabaseModel):
        async def get_response(self, *args, **kwargs):
            self.inputs.append(kwargs["input"])
            phase = len(self.inputs)
            operations = ([
                ("patch-a", {"type": "create_file", "path": "a.md", "diff": "+Alpha\n"}),
                ("patch-b", {"type": "create_file", "path": "b.md", "diff": "+Beta\n"}),
            ] if phase == 1 else [
                ("patch-update", {"type": "update_file", "path": "a.md", "diff": "@@\n-Alpha\n+Changed\n"}),
                ("patch-delete", {"type": "delete_file", "path": "b.md"}),
                ("patch-failure", {"type": "create_file", "path": "a.md", "diff": "+Duplicate\n"}),
            ] if phase == 2 else [])
            return ModelResponse(output=[
                ResponseApplyPatchToolCall(id=call_id, type="apply_patch_call",
                                          call_id=call_id, status="completed", operation=operation)
                for call_id, operation in operations
            ], usage=Usage(), response_id=f"response-{phase}")

    tool = create_native_apply_patch_tool()
    original_metadata = tool.custom_data_extractor
    observed_metadata = []

    def capture_metadata(data):
        result = original_metadata(data)
        observed_metadata.append(result)
        return result

    tool.custom_data_extractor = capture_metadata
    async with proactive_work_log({"strategy": "TopicStrategy"}, "synthetic-model") as hooks:
        hooks.bind_native_patch_logging([tool])
        await Runner.run(Agent(name="ApplicationDataUpdate", model=PatchModel(), tools=[tool]),
                         "Edit files", context=SimpleNamespace(root_dir=str(tmp_path)),
                         hooks=hooks, run_config=RunConfig(tracing_disabled=True))
    assert (tmp_path / "a.md").read_text().strip() == "Changed"
    assert not (tmp_path / "b.md").exists()
    transcript = (work_log_directory / WORK_LOG_FILENAME).read_text()
    for call_id in ("patch-a", "patch-b", "patch-update", "patch-delete", "patch-failure"):
        assert transcript.count(f"Tool finished: apply_patch call_id={call_id} ") == 1
    assert "call_id=patch-failure status=failed" in transcript
    assert "'path': 'a.md'" in transcript and "'diff': '@@\\n-Alpha\\n+Changed\\n'" in transcript
    assert "Input: None" not in transcript and "apply_patch:" not in transcript
    assert "Tool Calls: 5" in transcript
    assert len(observed_metadata) == 5
    assert hooks._patch_calls == set() and hooks.processor.trace_states == {}


@pytest.mark.asyncio
async def test_cancelled_native_patch_logs_real_pending_id_and_closes_state(work_log_directory, tmp_path):
    from openai.types.responses import ResponseApplyPatchToolCall
    from siada.tools.coder.native_file_tools import create_native_apply_patch_tool

    started = asyncio.Event()
    observed = []

    class PatchModel(DatabaseModel):
        async def get_response(self, *args, **kwargs):
            return ModelResponse(output=[ResponseApplyPatchToolCall(
                id="patch-waiting", type="apply_patch_call", call_id="pending-patch",
                status="completed", operation={"type": "create_file", "path": "waiting.md", "diff": "+Waiting\n"},
            )], usage=Usage(), response_id="pending-response")

    class WaitingEditor:
        async def create_file(self, operation):
            started.set()
            await asyncio.Event().wait()

    tool = create_native_apply_patch_tool()
    tool.editor = WaitingEditor()

    async def run():
        async with proactive_work_log({"strategy": "TopicStrategy"}, "synthetic-model") as hooks:
            observed.append(hooks)
            hooks.bind_native_patch_logging([tool])
            await Runner.run(Agent(name="ApplicationDataUpdate", model=PatchModel(), tools=[tool]),
                             "Create file", context=SimpleNamespace(root_dir=str(tmp_path)),
                             hooks=hooks, run_config=RunConfig(tracing_disabled=True))

    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    transcript = (work_log_directory / WORK_LOG_FILENAME).read_text()
    assert "Incomplete tool calls: ['pending-patch']" in transcript
    assert "CancelledError" in transcript and "TRACE ENDED" in transcript
    assert observed[0]._patch_calls == set() and observed[0].processor.trace_states == {}


@pytest.mark.asyncio
async def test_concurrent_transcripts_keep_counters_and_correlation_separate(work_log_directory):
    hooks_seen = []
    async def run(name, calls):
        with log_scope(request_id=f"request-{name}", agent_run_id=f"run-{name}"):
            async with proactive_work_log({"strategy": name}, "synthetic-model") as hooks:
                hooks_seen.append(hooks)
                for index in range(calls):
                    await hooks.on_llm_start(None, None, None, [{"role": "user", "content": f"{name}-{index}"}])
                    await hooks.on_llm_end(None, None, ModelResponse(output=[], usage=Usage(
                        input_tokens=2, output_tokens=3, total_tokens=5), response_id=f"response-{name}-{index}"))
    await asyncio.gather(run("TopicStrategy", 1), run("GoalStrategy", 2))
    transcript = (work_log_directory / WORK_LOG_FILENAME).read_text()
    assert "Model Calls: 1" in transcript and "Model Calls: 2" in transcript
    assert "Tokens: Input=2, Output=3, Total=5" in transcript
    assert "Tokens: Input=4, Output=6, Total=10" in transcript
    assert "agentRunId=run-TopicStrategy" in transcript and "agentRunId=run-GoalStrategy" in transcript
    assert all(not hook.processor.trace_states for hook in hooks_seen)
    assert len(logging.getLogger(hooks_seen[0].processor.logger.name).handlers) == 1