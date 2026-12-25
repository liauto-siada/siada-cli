import asyncio
import atexit
import os
import re
import threading
import time
import uuid
from concurrent.futures import Future
from contextvars import copy_context
from pathlib import Path
from time import perf_counter
from typing import List, Optional

from agents import function_tool, RunContextWrapper

from siada.foundation.code_agent_context import CodeAgentContext
from siada.foundation.logging import logger
from siada.services.command_scope import CommandScope, current_command_scope
from siada.tools.coder import cmd_runner
from siada.tools.coder.cmd_runner import MAX_OUTPUT_LENGTH, run_cmd_impl
from siada.tools.coder.observation.observation import FunctionCallResult
from siada.utils import DirectoryUtils
from siada.foundation.context import get_context_var
from siada.tools.resolve_cwd import resolve_cwd


DEFAULT_TIMEOUT_S = 60   # 1 minute
MAX_TIMEOUT_S = 600      # 10 minutes
_CLEANUP_GRACE_S = 1.0
# ThreadPoolExecutor joins workers before atexit. Own one daemon thread per
# admitted PTY so a stalled worker cannot force an unbounded interpreter join.
_pty_workers: dict[threading.Thread, CommandScope] = {}
_workers_lock = threading.Lock()
_shutting_down = False


@atexit.register
def _shutdown_pty_workers() -> None:
    global _shutting_down
    with _workers_lock:
        _shutting_down = True
        active = _pty_workers.copy()
    deadline = time.monotonic() + _CLEANUP_GRACE_S
    for scope in set(active.values()):
        scope.cancel_ptys()
    for thread in active:
        thread.join(max(0, deadline - time.monotonic()))

# Model-facing tool description, concatenated from the two parts below:
# - _RUN_CMD_BEHAVIOR_DOCS: behavior guidance (when to parallelize, what to do
#   with truncated output, how to handle long commands).
# - _RUN_CMD_ARGS_DOCS: parameter docs.
# Parameter docs deliberately live in the description instead of the function
# docstring: the SDK's docstring-style sniffing (griffe) breaks silently — e.g.
# when "Args:" is not preceded by a blank line — while the description is sent
# to the model verbatim. The f-string keeps the timeout values in sync with
# the constants above.
_RUN_CMD_BEHAVIOR_DOCS = f"""Execute a shell command from the workspace root — for listing files, checking git status, running builds, executing tests, etc.

- Commands must be non-interactive: a command that waits for follow-up input (confirmation prompt, editor, interactive console) will block until it times out. Use non-interactive forms instead, e.g. `git --no-pager log`, `apt-get -y`; pipe or redirect input the command would otherwise prompt for. (Pagers are already disabled via environment variables, so plain `git log` is safe.)
- When you need several independent commands, emit multiple `run_cmd` calls in the same response so they run in parallel instead of serializing them across turns; when independent reads, searches, or edits are also needed, emit those tool calls in the same response too.
- Output is capped at {MAX_OUTPUT_LENGTH:,} characters and cut off with a truncation notice; pipe through grep/head/tail, or redirect to a file and read the parts you need, when dealing with large output.
- For long-running commands, run them in the background and redirect output to a tmp file that you can read from later (e.g. `nohup ... > /tmp/x.log 2>&1 &`) instead of waiting on a long `timeout`.
- A multi-line construct (heredoc, loop, if-statement) must be sent as one `command` string — embedded newlines are fine, but splitting it across multiple calls runs each piece in a separate shell and fails.
"""

_RUN_CMD_ARGS_DOCS = f"""
Args:
    command: The shell command to execute.
    cwd: Working directory for command execution. If not provided, defaults to the current workspace directory.
    timeout: Timeout in seconds. If not specified, the command times out after {DEFAULT_TIMEOUT_S}s; values are capped at {MAX_TIMEOUT_S}s ({MAX_TIMEOUT_S // 60} minutes).
"""

RUN_CMD_DOCS = _RUN_CMD_BEHAVIOR_DOCS + _RUN_CMD_ARGS_DOCS


def _command_start(context: RunContextWrapper[CodeAgentContext]) -> float | None:
    from siada.agent_hub.coder.prompt.selection.model_features import is_gpt63_or_newer_model

    config = getattr(context.context, "model_run_config", None)
    return perf_counter() if is_gpt63_or_newer_model(getattr(config, "model_name", None)) else None


def _command_content(code: int, output: str, elapsed: float | None) -> str:
    if elapsed is None:
        return str((code, output))
    return f"Wall time: {elapsed:.4f} seconds\nProcess exited with code {code}\nOutput:\n{output}"


class RunCmdResult(FunctionCallResult):
    """This data class represents the output of a command."""

    def __init__(self, command: str, output: str, code: int, cwd: str = None, *, started: float | None = None):
        self.elapsed = perf_counter() - started if started is not None else None
        self.command = command
        self.output = output
        self.code = code if code is not None else 1
        self.cwd = cwd or os.getcwd()
        # Stable id for persistence across multiple .content property reads
        self.call_id = str(uuid.uuid4())
        self._content_cache: Optional[str] = None

    @property
    def content(self) -> str:
        """Return the command output as content with truncation if needed."""
        if self._content_cache is not None:
            return self._content_cache

        raw_content = _command_content(self.code, self.output, self.elapsed)

        # Apply tool output truncation strategy
        self._content_cache = _truncate_tool_output_if_needed(
            content=raw_content,
            call_id=self.call_id,
            cwd=self.cwd,
        )
        return self._content_cache

    def format_for_display(self) -> str:
        if self.code == 0:
            return f"`{self.command}` executed successfully! \n {self.content}"
        else:
            return f"`{self.command}` executed with code: {self.code}!"

    def format_for_display_im(self) -> str:
        """IM-friendly display: clean output wrapped in code block."""
        import re
        IM_OUTPUT_MAX_CHARS = 3000

        header = "✅ **success**" if self.code == 0 else f"❌ **failed** (exit code: {self.code})"

        output = self.output or ""
        # Normalize line endings and strip ANSI escape sequences
        output = output.replace("\r\n", "\n").replace("\r", "")
        output = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", output)
        output = re.sub(r"\x1b\][^\x07]*\x07", "", output)

        if not output.strip():
            return header

        # Truncate
        if len(output) > IM_OUTPUT_MAX_CHARS:
            cut_pos = output.rfind("\n", 0, IM_OUTPUT_MAX_CHARS)
            output = output[:cut_pos] if cut_pos > 0 else output[:IM_OUTPUT_MAX_CHARS]
            output += "\n... (truncated)"

        # Wrap in code block with enough backticks
        ticks = "```"
        while ticks in output:
            ticks += "`"
        return f"{header}\n{ticks}\n{output}\n{ticks}"

    def __str__(self):
        return self.content


# ---- Tool output truncation --------------------------------

# Default threshold: 200KB ( 4 chars~= 1 token in english)
DEFAULT_TRUNCATE_TOOL_OUTPUT_THRESHOLD = 200_000
# Default lines to keep after truncation
DEFAULT_TRUNCATE_TOOL_OUTPUT_LINES = 1000
# Force wrap width for ultra-long single line outputs
WRAP_WIDTH = 120


def _safe_output_file_name(call_id: str) -> str:
    """Create a safe file name from call_id."""
    base = os.path.basename(call_id)
    base = re.sub(r"[^a-zA-Z0-9._-]+", "_", base)
    if not base:
        base = "tool_call"
    return f"{base}.output"


def _get_dynamic_truncation_threshold(static_threshold: int) -> int:
    """Compute a dynamic threshold if context info is available.

    Mirrors gemini-cli logic:
      threshold = min(4 * (tokenLimit - usedTokens), staticThreshold)

    Here we try to read from global contextvars set by the interaction loop.
    """
    try:
        # set by conversation_turn._print_context_usage (best-effort)
        used_tokens = int(get_context_var("last_prompt_token_count", 0) or 0)
        token_limit = int(get_context_var("model_context_window", 0) or 0)
    except Exception:
        return static_threshold

    if token_limit <= 0:
        return static_threshold

    remaining = max(0, token_limit - used_tokens)
    dynamic = 4 * remaining
    return min(dynamic, static_threshold)


def _wrap_long_lines_if_needed(lines: List[str], truncate_lines: int) -> List[str]:
    """If the output has too few lines to truncate by lines, force-wrap long lines."""
    has_long_line = any(len(line) > WRAP_WIDTH for line in lines)
    if not has_long_line:
        return lines
    
    wrapped: List[str] = []
    for line in lines:
        if len(line) > WRAP_WIDTH:
            for i in range(0, len(line), WRAP_WIDTH):
                wrapped.append(line[i : i + WRAP_WIDTH])
        else:
            wrapped.append(line)
    return wrapped


def _truncate_tool_output_if_needed(content: str, call_id: str, cwd: str) -> str:
    """Truncate oversized tool output while preserving head+tail and persisting full output."""
    # Allow env overrides for testing / tuning
    static_threshold = int(
        os.environ.get(
            "SIADA_TRUNCATE_TOOL_OUTPUT_THRESHOLD",
            DEFAULT_TRUNCATE_TOOL_OUTPUT_THRESHOLD,
        )
    )
    truncate_lines = int(
        os.environ.get(
            "SIADA_TRUNCATE_TOOL_OUTPUT_LINES",
            DEFAULT_TRUNCATE_TOOL_OUTPUT_LINES,
        )
    )

    # layer 2 (dynamic threshold) - best effort
    threshold = _get_dynamic_truncation_threshold(static_threshold)

    if static_threshold <= 0 or truncate_lines <= 0:
        return content

    if len(content) <= threshold:
        return content

    # Step 2: split and optionally wrap long lines (when too few lines to truncate)
    lines = content.splitlines()
    lines = _wrap_long_lines_if_needed(lines, truncate_lines)

    # Step 3: keep head 20% + tail 80%
    head = max(1, truncate_lines // 5)  # 20%
    beginning = lines[:head]
    end = lines[-(truncate_lines - head) :] if len(lines) > head else []

    truncated_content = (
        "\n".join(beginning)
        + "\n... [CONTENT TRUNCATED] ...\n"
        + "\n".join(end)
    ).rstrip()

    # Step 4: persist full content
    project_temp_dir = DirectoryUtils.get_project_temp_dir(cwd)
    output_file = os.path.join(project_temp_dir, _safe_output_file_name(call_id))
    try:
        Path(project_temp_dir).mkdir(parents=True, exist_ok=True)
        Path(output_file).write_text(content, encoding="utf-8", errors="replace")
    except Exception:
        # If persistence fails, still return truncated content
        output_file = ""

    # Step 5: append reference to full output
    if output_file:
        truncated_content += f"\n\n[Full output saved to: {output_file}]"

    return truncated_content


def _effective_timeout(timeout: int | None) -> int:
    return min(int(timeout), MAX_TIMEOUT_S) if timeout and timeout > 0 else DEFAULT_TIMEOUT_S


def _run_cmd_impl_tool(
    context: RunContextWrapper[CodeAgentContext], command: str, cwd: str | None = None,
    timeout: int | None = None, *, reserved_deadline: float | None = None,
    started: float | None = None,
) -> FunctionCallResult:
    """Shared implementation for both TUI and IM run_cmd variants."""
    effective_cwd = resolve_cwd(context, cwd)
    effective_timeout = _effective_timeout(timeout)
    from siada.tools.coder.cmd_runner import _validate_cwd
    if reserved_deadline is None:
        started = _command_start(context)
    cwd_error = _validate_cwd(effective_cwd)
    if cwd_error:
        return RunCmdResult(command=command, output=cwd_error, code=1, cwd=effective_cwd, started=started)
    if getattr(context.context, "is_subagent", False):
        from siada.tools.coder.cmd_runner import run_cmd_subprocess
        code, output = run_cmd_subprocess(command=command, verbose=False, cwd=effective_cwd, timeout=effective_timeout)
    else:
        code, output = run_cmd_impl(
            command=command, verbose=False,
            cwd=effective_cwd, timeout=effective_timeout, error_print=logger.error,
            reserved_deadline=reserved_deadline,
        )
    return RunCmdResult(command=command, output=output, code=code, cwd=effective_cwd, started=started)


async def _submit_pty(
    context: RunContextWrapper[CodeAgentContext], command: str, cwd: str | None,
    timeout: int | None, deadline: float, started: float | None, scope: CommandScope,
) -> asyncio.Future:
    result: Future[FunctionCallResult] = Future()
    worker_context = copy_context()

    def execute() -> None:
        try:
            if result.set_running_or_notify_cancel():
                result.set_result(worker_context.run(
                    _run_cmd_impl_tool, context, command, cwd, timeout,
                    reserved_deadline=deadline, started=started,
                ))
        except BaseException as error:
            result.set_exception(error)
        finally:
            # The worker retains capacity even if the caller's loop exits.
            cmd_runner.release_pty()
            with _workers_lock:
                _pty_workers.pop(thread, None)

    if not cmd_runner.try_acquire_pty(deadline):
        logger.info("[run_cmd][pty-spawn] stage=waiting")
        while not cmd_runner.try_acquire_pty(deadline):
            await asyncio.sleep(min(cmd_runner.PTY_POLL_INTERVAL, deadline - time.monotonic()))
    try:
        thread = threading.Thread(target=execute, name="pty-command", daemon=True)
        with _workers_lock:
            if _shutting_down:
                raise cmd_runner.PtySpawnAborted("cancelled")
            _pty_workers[thread] = scope
            try:
                thread.start()
            except BaseException:
                del _pty_workers[thread]
                raise
    except BaseException:
        cmd_runner.release_pty()
        raise
    return asyncio.wrap_future(result)


def _observe_cleanup(task: asyncio.Future) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error("[run_cmd] background cleanup failed", exc_info=error)


@function_tool(
    name_override="run_cmd", description_override=RUN_CMD_DOCS
)
async def run_cmd(context: RunContextWrapper[CodeAgentContext], command: str, cwd: str | None = None, timeout: int | None = None) -> FunctionCallResult:
    scope = current_command_scope.get() or CommandScope()
    token = current_command_scope.set(scope)
    task = None
    try:
        if getattr(context.context, "is_subagent", False) or not cmd_runner.uses_acp_pty():
            task = asyncio.create_task(asyncio.to_thread(_run_cmd_impl_tool, context, command, cwd, timeout))
            return await asyncio.shield(task)
        budget = _effective_timeout(timeout)
        deadline = time.monotonic() + budget
        started = _command_start(context)
        try:
            task = await _submit_pty(context, command, cwd, timeout, deadline, started, scope)
            remaining = max(0, deadline - time.monotonic()) + _CLEANUP_GRACE_S
            done, _ = await asyncio.wait([task], timeout=remaining)
            if done:
                return task.result()
            # Bound the wait while the event loop can run. This cannot preempt
            # a native operation that holds the interpreter lock.
            task.add_done_callback(_observe_cleanup)
            logger.warning("[run_cmd][pty] stage=worker_overdue")
            raise cmd_runner.PtySpawnAborted("timeout")
        except cmd_runner.PtySpawnAborted as error:
            output = (f"Command timed out after {budget} seconds" if error.reason == "timeout"
                      else "Command interrupted by user (Ctrl+C)")
            return RunCmdResult(command, output, 1, resolve_cwd(context, cwd), started=started)
    except asyncio.CancelledError:
        scope.event.set()
        if task is not None:
            cleanup = asyncio.create_task(asyncio.to_thread(scope.cancel))
            for future in (task, cleanup):
                future.add_done_callback(_observe_cleanup)
            _, pending = await asyncio.wait([task, cleanup], timeout=_CLEANUP_GRACE_S)
            if pending:
                logger.warning("[run_cmd] cancellation cleanup continues in background")
        raise
    finally:
        current_command_scope.reset(token)
