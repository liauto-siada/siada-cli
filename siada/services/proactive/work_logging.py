"""Run-local work transcripts with daily rotation and thirty-day retention."""

import asyncio
import hashlib
import inspect
import json
import logging
import re
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable

from agents import ApplyPatchTool, RunHooks
from agents.tool import ApplyPatchToolCustomDataContext

from siada.agent_hub.coder.tracing.logger_tracing_processor import LoggerTracingProcessor
from siada.foundation.log_context import log_fields
from siada.foundation.logging import FileFormatter, SafeTimedRotatingFileHandler

if TYPE_CHECKING:
    from agents import Tool

WORK_LOG_FILENAME = "proactive_agent.log"
WORK_LOG_KEEP_DAYS = 30
_logger_lock = threading.Lock()


def _log_directory() -> Path:
    from siada.foundation import logging as foundation_logging
    return Path(foundation_logging.log_dir).resolve()


class ProactiveWorkFileHandler(SafeTimedRotatingFileHandler):
    """Limit retention by calendar age even when the daemon writes infrequently."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        super().__init__(
            str(directory / WORK_LOG_FILENAME), when="midnight", interval=1,
            backupCount=WORK_LOG_KEEP_DAYS - 1, maxBytes=0, encoding="utf-8", delay=True,
        )
        self._cleanup_date = None

    def getFilesToDelete(self) -> list[str]:
        expired = set(super().getFilesToDelete())
        cutoff = datetime.now().date() - timedelta(days=WORK_LOG_KEEP_DAYS - 1)
        directory = Path(self.baseFilename).parent
        for path in directory.glob(f"{WORK_LOG_FILENAME}.*"):
            suffix = path.name.removeprefix(WORK_LOG_FILENAME + ".")
            match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:\.\d+)?", suffix)
            if match and path.is_file() and not path.is_symlink():
                try:
                    day = datetime.strptime(match[1], "%Y-%m-%d").date()
                except ValueError:
                    continue
                if day < cutoff:
                    expired.add(str(path))
        return sorted(expired)

    def emit(self, record: logging.LogRecord) -> None:
        today = datetime.now().date()
        if self._cleanup_date != today:
            for filename in self.getFilesToDelete():
                Path(filename).unlink(missing_ok=True)
            self._cleanup_date = today
        super().emit(record)


def _work_logger() -> logging.Logger:
    directory = _log_directory()
    name = hashlib.sha256(str(directory).encode()).hexdigest()[:16]
    logger = logging.getLogger(f"siada.proactive.work.{name}")
    with _logger_lock:
        if not logger.handlers:
            handler = ProactiveWorkFileHandler(directory)
            handler.setFormatter(FileFormatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
            logger.propagate = False
    return logger


class _WorkTracingProcessor(LoggerTracingProcessor):
    """Reuse the coder's transcript formatting without global SDK trace registration."""

    def __init__(self, logger: logging.Logger, correlation: dict) -> None:
        super().__init__(console_output=False, use_colors=False, show_system_messages=True)
        self.logger, self.correlation = logger, correlation

    def _print(self, message: str, output_file=None) -> None:
        self.logger.info(message, extra=self.correlation)


def _messages(items: list[dict]) -> list[dict]:
    messages = []
    for item in items:
        kind = item.get("type")
        if kind in {"function_call_output", "apply_patch_call_output", "custom_tool_call_output"}:
            messages.append({"role": "tool", "content": item})
        elif "role" not in item:
            messages.append({"role": "assistant", "content": item})
        else:
            content = item.get("content", "")
            if isinstance(content, list):
                content = [
                    {"type": "text", "text": part.get("text", "")}
                    if part.get("type") in {"input_text", "output_text"} else part
                    for part in content
                ]
            messages.append({**item, "content": content})
    return messages


def _arguments(value: Any) -> Any:
    """Expand JSON tool arguments, including the database tool's nested request."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return value
    if isinstance(value, dict) and isinstance(value.get("request_json"), str):
        return {**value, "request_json": _arguments(value["request_json"])}
    return value


class ProactiveWorkHooks(RunHooks):
    """One hook instance owns model/tool counters and transcript state for one run."""

    def __init__(self, logger: logging.Logger, task: dict, model_name: str, correlation: dict,
                 *, agent_name: str = "ApplicationDataUpdate") -> None:
        self.processor = _WorkTracingProcessor(logger, correlation)
        self.trace = SimpleNamespace(
            trace_id=uuid.uuid4().hex,
            name=f"{agent_name}:{task.get('strategy', 'production')}",
            group_id=correlation.get("agentRunId"),
        )
        self.task, self.model_name = task, model_name
        self._lock = threading.RLock()
        self._model_started = 0.0
        self._tools: dict[str, float] = {}
        self._patch_calls: set[str] = set()

    async def _call(self, function: Callable[..., None], *args) -> None:
        def invoke():
            with self._lock:
                function(*args)
        operation = asyncio.create_task(asyncio.to_thread(invoke))
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError as exc:
            # Finish an admitted log write before closing this run's trace state.
            await operation
            raise exc

    async def start(self) -> None:
        await self._call(self.processor.on_trace_start, self.trace)
        details = {key: self.task[key] for key in ("strategy", "trigger_reason", "application_type") if key in self.task}
        await self._call(self.processor._print, f"Task: {details}")

    async def finish(self, error: BaseException | None = None) -> None:
        if error is not None:
            await self._call(self.processor._print, f"Run failed: {type(error).__name__}: {error}")
        if self._tools or self._patch_calls:
            await self._call(self.processor._print,
                             f"Incomplete tool calls: {[*self._tools, *self._patch_calls]}")
        await self._call(self.processor.on_trace_end, self.trace)
        self._tools.clear()
        self._patch_calls.clear()

    async def on_agent_start(self, context, agent) -> None:
        await self._call(self.processor._print, f"Agent started: {agent.name}")

    async def on_agent_end(self, context, agent, output) -> None:
        await self._call(self.processor._print, f"Agent finished: {agent.name}\nFinal output: {output}")

    async def on_llm_start(self, context, agent, system_prompt, input_items) -> None:
        self._model_started = perf_counter()
        messages = _messages(input_items)
        if system_prompt:
            messages.insert(0, {"role": "system", "content": system_prompt})
        data = SimpleNamespace(type="generation", model=self.model_name, input=messages)
        await self._call(self.processor.on_span_start, SimpleNamespace(
            trace_id=self.trace.trace_id, span_data=data))

    async def on_llm_end(self, context, agent, response) -> None:
        output = [item.model_dump(exclude_none=True) if hasattr(item, "model_dump") else item
                  for item in response.output]
        for item in output:
            if isinstance(item, dict) and item.get("type") == "apply_patch_call":
                self._patch_calls.add(item["call_id"])
        output = [{**item, "content": item["summary"]}
                  if isinstance(item, dict) and item.get("type") == "reasoning" and not item.get("content")
                  and item.get("summary") else item for item in output]
        output = [{**item, "arguments": _arguments(item.get("arguments"))}
                  if isinstance(item, dict) and item.get("type") == "function_call" else item for item in output]
        usage = response.usage
        data = SimpleNamespace(type="generation", output=output, usage={
            "total_input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
            "total_tokens": usage.total_tokens,
        })
        await self._call(self.processor.on_span_end, SimpleNamespace(trace_id=self.trace.trace_id, span_data=data))
        await self._call(self.processor._print, f"Model duration: {perf_counter() - self._model_started:.3f}s")

    def _tool_id(self, context, tool) -> str:
        return getattr(context, "tool_call_id", None) or f"{tool.name}:{id(context)}"

    async def on_tool_start(self, context, agent, tool) -> None:
        # Native patch hooks receive the shared run context without call metadata.
        # The SDK's custom-data callback supplies authoritative ID, operations and status.
        if isinstance(tool, ApplyPatchTool):
            return
        call_id = self._tool_id(context, tool)
        self._tools[call_id] = perf_counter()
        arguments = _arguments(getattr(context, "tool_arguments", None))
        await self._call(self.processor._print, f"Tool started: {tool.name} call_id={call_id}\nInput: {arguments}")

    async def on_tool_end(self, context, agent, tool, result) -> None:
        if isinstance(tool, ApplyPatchTool):
            return
        call_id = self._tool_id(context, tool)
        started = self._tools.pop(call_id, perf_counter())
        output = result.model_dump(exclude_none=True) if hasattr(result, "model_dump") else result
        data = SimpleNamespace(type="function", name=tool.name, input=_arguments(getattr(context, "tool_arguments", None)),
                               output=output, mcp_data=None)
        await self._call(self.processor.on_span_end, SimpleNamespace(trace_id=self.trace.trace_id, span_data=data))
        await self._call(self.processor._print, f"Tool finished: {tool.name} call_id={call_id} "
                                               f"duration={perf_counter() - started:.3f}s")

    def bind_native_patch_logging(self, tools: list["Tool"]) -> None:
        """Preserve patch presentation metadata while logging each real native call."""
        for tool in tools:
            if isinstance(tool, ApplyPatchTool):
                self._bind_patch_tool(tool)

    def _bind_patch_tool(self, tool: ApplyPatchTool) -> None:
        original = tool.custom_data_extractor

        async def extract(data: ApplyPatchToolCustomDataContext) -> Any:
            try:
                if original is not None:
                    result = original(data)
                    return await result if inspect.isawaitable(result) else result
                return None
            finally:
                call_id = data.raw_item["call_id"]
                operations = [
                    {"type": op.type, "path": op.path, "diff": op.diff,
                     **({"move_to": op.move_to} if op.move_to is not None else {})}
                    for op in data.operations
                ]
                arguments = operations[0] if len(operations) == 1 else operations
                await self._call(self.processor.on_span_end, SimpleNamespace(
                    trace_id=self.trace.trace_id,
                    span_data=SimpleNamespace(type="function", name=tool.name, input=arguments,
                                              output=data.output, mcp_data=None)))
                await self._call(self.processor._print,
                                 f"Tool finished: {tool.name} call_id={call_id} status={data.status}\n"
                                 f"Input: {arguments}\nOutput: {data.output}")
                self._patch_calls.discard(call_id)

        tool.custom_data_extractor = extract


@asynccontextmanager
async def proactive_work_log(
    task: dict, model_name: str, *, agent_name: str = "ApplicationDataUpdate",
) -> AsyncIterator[ProactiveWorkHooks]:
    """Write a complete local transcript without changing global tracing/exporters."""
    correlation = log_fields()
    correlation["agent"] = agent_name
    logger = await asyncio.to_thread(_work_logger)
    hooks = ProactiveWorkHooks(logger, task, model_name, correlation, agent_name=agent_name)
    error = None
    try:
        await hooks.start()
        yield hooks
    except BaseException as exc:
        error = exc
        raise
    finally:
        await hooks.finish(error)