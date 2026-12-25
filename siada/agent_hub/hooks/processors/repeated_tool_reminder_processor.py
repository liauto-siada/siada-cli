"""
Repeated Tool Call Reminder Processor (shared by GLM and DeepSeek)

Event-triggered — not periodic — reminder for main and notebook page coding agents on the
GLM-5.2-and-later and DeepSeek families. Consecutive model turns in the current
human turn each making exactly one completed call to the same tool with
equivalent (normalized) arguments earn escalating hidden ``role=user``
reminders at exactly 3, 5 and 8 calls. Each reminder asks the model to use the
results, change its next step or state what blocks it.

Why this shape:
- Only sequential single-call turns count: a parallel batch, a different
  tool or different arguments breaks the streak, and a real human message
  ends the scan, so a new human turn never inherits an old streak. Hidden
  runtime user items (other reminders, the Git snapshot) are transparent.
- Only exact thresholds trigger; calls beyond eight earn no more reminders.
  The scan recognizes a ninth call so a longer streak cannot look like eight.
  A truncated scan or compacted request with no known streak boundary fails
  closed. A retry after
  admission reuses any reminder already delivered after the latest tool result.
- The reminder is a separate ``role=user`` message whose text is wrapped in
  ``<system-reminder>`` only as an application-level boundary; the target
  chat protocols reject mid-conversation ``role=system`` messages.
- The tool name must be a tool registered on the agent and is escaped;
  arguments and tool output never appear in the reminder or in logs.

Delivery mirrors TodoReminderProcessor: ``on_llm_start`` appends to the
real per-call input and OVERWRITES its own pending queue (a retried call
replays an uncommitted item or recomputes the reminder). The effective-context
bridge owns persistence at request admission, before the model call; legacy
runs without the bridge persist through ``on_llm_end`` after a response.
"""

import json
import re
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

from agents import (
    Agent,
    AgentHooks,
    ModelResponse,
    RunContextWrapper,
    TContext,
    TResponseInputItem,
    Tool,
)

from siada.agent_hub.coder.prompt.selection.model_features import (
    uses_repeated_tool_reminder,
)
from siada.agent_hub.context_filter.utils import _normalize_to_responses_items
from siada.agent_hub.hooks.processors.reminder_persistence_utils import (
    persist_pending_reminder_items,
    replay_uncommitted_reminder,
)
from siada.foundation.code_agent_context import CodeAgentContext
from siada.foundation.logging import logger
from siada.support.message_classifier import is_hidden_runtime_content

REPEAT_THRESHOLDS = (3, 5, 8)
_MAX_STREAK_CALLS = REPEAT_THRESHOLDS[-1] + 1

# Only normalize and compare arguments in the bounded recent tool tail.
# Checkpoint provenance is inspected separately without parsing old arguments.
_MAX_SCANNED_ITEMS = 400

# Explicit coding entry points; unrelated agents and sub-agents remain excluded.
_CODING_AGENT_NAMES = {"CodeGenAgent", "JournalInteractiveCode"}

_TOOL_OUTPUT_TYPES = {
    "function_call_output",
    "custom_tool_call_output",
    "computer_call_output",
    "local_shell_call_output",
    "shell_call_output",
    "apply_patch_call_output",
}

_SAFE_TOOL_NAME = re.compile(r"[^A-Za-z0-9_.:\-]")

REPEATED_TOOL_REMINDER_TEMPLATE = (
    '<system-reminder source="siada.runtime.repeated-tool">\n'
    "Three completed calls to {tool_name} used equivalent arguments in this task. "
    "Read their results before the next call. Choose a materially different argument "
    "or method based on the evidence. If the same call is warranted by a changed "
    "condition, explain that condition briefly; if you are blocked, say what is "
    "missing. Do not repeat this reminder to the user.\n"
    "</system-reminder>"
)


_REMINDER_TEMPLATES = {
    # Preserve the original third-call text for deduplication of old sessions.
    3: REPEATED_TOOL_REMINDER_TEMPLATE,
    5: (
        '<system-reminder source="siada.runtime.repeated-tool">\n'
        "Five completed calls to {tool_name} used equivalent arguments in this task. "
        "Before another call, analyze the existing results and identify what new "
        "evidence the next call would provide. Choose a materially different "
        "argument or method unless new evidence or a changed condition warrants "
        "the same call; explain that basis briefly. If you are blocked, say what "
        "is missing. Do not repeat this reminder to the user.\n"
        "</system-reminder>"
    ),
    8: (
        '<system-reminder source="siada.runtime.repeated-tool">\n'
        "Eight completed calls to {tool_name} used equivalent arguments in this task. "
        "Do not make another unchanged call without new evidence or a changed "
        "condition that justifies it. Review the existing results, switch to a "
        "different method, or state what is missing if you cannot proceed. If the "
        "same call is justified, explain the new evidence or changed condition "
        "briefly before calling. Do not repeat this reminder to the user.\n"
        "</system-reminder>"
    ),
}


@dataclass(frozen=True)
class RepeatedToolStreak:
    """A completed repeat streak, capped at one call beyond the final threshold."""

    tool_name: str
    completed_calls: int


def _normalize_arguments(raw: Any) -> str:
    """Canonical form of tool arguments so key order / spacing don't matter."""
    if isinstance(raw, (dict, list)):
        value = raw
    else:
        text = "" if raw is None else str(raw).strip()
        if not text:
            return ""
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return text
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(value)


def _single_call_key(turn: List[dict]) -> Optional[Tuple[str, str]]:
    """(tool name, normalized arguments) of a turn with exactly one function call."""
    if len(turn) != 1 or turn[0].get("type") != "function_call":
        return None
    call = turn[0]
    return str(call.get("name") or ""), _normalize_arguments(call.get("arguments"))


def _partial_request_ids(input_items: List[Any]) -> set[int]:
    """Identify retained requests whose pre-compaction tool history is missing.

    Use object identity, not content: a later human request with identical text
    is still a new boundary. User messages pass through normalization unchanged.
    Older checkpoints without a retained-request count fail closed.
    """
    partial_requests = set()
    remaining = 0
    for item in input_items:
        if not isinstance(item, dict):
            continue
        data = item.get("provider_data")
        marker = data.get("siada_compaction") if isinstance(data, dict) else None
        if isinstance(marker, dict) and marker.get("version") == 1 and marker.get("kind") in ("checkpoint", "basic_trim"):
            count = marker.get("retained_request_count")
            remaining = count if type(count) is int and count >= 0 else None
            partial_requests.add(id(item))
            continue
        if (item.get("role") == "user" and item.get("type") in (None, "message")
                and not is_hidden_runtime_content(item.get("content"))):
            if remaining is None or remaining > 0:
                partial_requests.add(id(item))
                if remaining is not None:
                    remaining -= 1
    return partial_requests


def find_repeated_tool_call(input_items: List[Any]) -> Optional[RepeatedToolStreak]:
    """Return a completed repeat streak of at least three single-call turns.

    Count at most nine calls: longer streaks must not retrigger at eight. When
    the bounded scan cannot establish where a shorter streak starts, return
    None rather than treating a truncated history as an exact threshold.
    """
    if not isinstance(input_items, list) or not input_items:
        return None
    partial_requests = _partial_request_ids(input_items)
    items = _normalize_to_responses_items(list(input_items[-_MAX_SCANNED_ITEMS:]))
    reached_boundary = len(input_items) <= _MAX_SCANNED_ITEMS

    completed_call_ids = set()
    # Model turns, most recent first; each holds that turn's tool call items.
    turns: List[List[dict]] = []
    current: Optional[List[dict]] = None
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        role = item.get("role")
        if item_type == "reasoning" or role in ("system", "developer"):
            continue
        if item_type in _TOOL_OUTPUT_TYPES:
            completed_call_ids.add(item.get("call_id"))
            if current is not None:
                turns.append(current)
                current = None
                if len(turns) >= _MAX_STREAK_CALLS:
                    break
            continue
        if role == "user" and item_type in (None, "message"):
            if is_hidden_runtime_content(item.get("content")):
                # Other reminders / the Git snapshot are not human input.
                continue
            # A retained request may have lost earlier identical calls. A
            # checkpoint itself is not human input either.
            reached_boundary = id(item) not in partial_requests
            break
        if current is None:
            current = []
        if item_type == "message":
            # Assistant text belongs to its turn but is not a tool call.
            continue
        current.append(item)
    if current is not None:
        turns.append(current)

    if not turns:
        return None
    key = _single_call_key(turns[0])
    if key is None or not key[0]:
        return None
    completed_calls = 0
    for turn in turns:
        if _single_call_key(turn) != key:
            break
        if turn[0].get("call_id") not in completed_call_ids:
            return None
        completed_calls += 1
    else:
        if not reached_boundary and completed_calls < _MAX_STREAK_CALLS:
            return None
    if completed_calls < REPEAT_THRESHOLDS[0]:
        return None
    return RepeatedToolStreak(key[0], completed_calls)


def build_repeated_tool_reminder_text(tool_name: str, completed_calls: int = 3) -> str:
    """Render a threshold's reminder; the tool name is escaped and bounded."""
    if completed_calls not in _REMINDER_TEMPLATES:
        raise ValueError("Unsupported repeated-tool reminder threshold")
    safe_name = _SAFE_TOOL_NAME.sub("_", tool_name)[:64] or "the tool"
    return _REMINDER_TEMPLATES[completed_calls].format(tool_name=safe_name)


def _has_reminder_after_latest_result(input_items: List[Any], reminder_text: str) -> bool:
    """A retry after request admission must reuse the already delivered reminder."""
    items = _normalize_to_responses_items(list(input_items[-_MAX_SCANNED_ITEMS:]))
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        if item.get("type") in _TOOL_OUTPUT_TYPES:
            break
        if item.get("role") != "user":
            continue
        content = item.get("content")
        if content == reminder_text:
            return True
        if isinstance(content, list) and len(content) == 1:
            part = content[0]
            if isinstance(part, dict) and part.get("text") == reminder_text:
                return True
    return False


class RepeatedToolReminderProcessor(AgentHooks):
    """Remind GLM-5.2+ and DeepSeek at 3, 5 and 8 unchanged tool calls."""

    @staticmethod
    def _current_model_name(context: RunContextWrapper[CodeAgentContext]) -> Optional[str]:
        try:
            session = getattr(context.context, "session", None)
            cfg = getattr(session, "siada_config", None)
            return getattr(cfg.llm_config, "model_name", None) if cfg else None
        except Exception:
            return None

    @staticmethod
    def _is_runtime_tool(agent: Agent[TContext], tool_name: str) -> bool:
        """Whether ``tool_name`` comes from this run's registered tools.

        Function tools are listed on ``agent.tools``; MCP tools are resolved
        by the SDK at run time, so an agent with MCP servers also accepts the
        name (the call already produced a result, so the SDK resolved it).
        """
        names = {getattr(tool, "name", None) for tool in (getattr(agent, "tools", None) or [])}
        return tool_name in names or bool(getattr(agent, "mcp_servers", None))

    async def on_llm_start(
        self,
        context: RunContextWrapper[CodeAgentContext],
        agent: Agent[TContext],
        system_prompt: Optional[str],
        input_items: list[TResponseInputItem],
    ) -> None:
        siada_context = context.context
        try:
            if replay_uncommitted_reminder(
                siada_context, input_items, "pending_repeated_tool_reminder_items",
            ):
                return
            # The pending item always belongs to the call being started: a
            # call that never reached on_llm_end must not leak its reminder
            # into a later call's persistence.
            if hasattr(siada_context, "pending_repeated_tool_reminder_items"):
                siada_context.pending_repeated_tool_reminder_items = []

            if getattr(agent, "name", None) not in _CODING_AGENT_NAMES:
                return
            if getattr(siada_context, "is_subagent", False):
                return
            if not uses_repeated_tool_reminder(self._current_model_name(context)):
                return
            if not isinstance(input_items, list) or not input_items:
                return

            streak = find_repeated_tool_call(input_items)
            if (streak is None or streak.completed_calls not in REPEAT_THRESHOLDS
                    or not self._is_runtime_tool(agent, streak.tool_name)):
                return

            reminder_text = build_repeated_tool_reminder_text(streak.tool_name, streak.completed_calls)
            if _has_reminder_after_latest_result(input_items, reminder_text):
                return
            reminder_item = {
                "role": "user",
                "content": reminder_text,
            }
            input_items.append(reminder_item)
            # OVERWRITE (never append): a retried call recomputes the same
            # reminder, so at most one copy is ever persisted.
            if hasattr(siada_context, "pending_repeated_tool_reminder_items"):
                siada_context.pending_repeated_tool_reminder_items = [dict(reminder_item)]
            logger.debug(
                "[RepeatedToolReminder] injected reminder after %d equivalent %s calls",
                streak.completed_calls,
                _SAFE_TOOL_NAME.sub("_", streak.tool_name)[:64],
            )
        except Exception as e:
            logger.debug(f"[RepeatedToolReminder] on_llm_start failed: {e}")

    async def on_llm_end(
        self,
        context: RunContextWrapper[CodeAgentContext],
        agent: Agent[TContext],
        response: ModelResponse,
    ) -> None:
        """Legacy persistence; bridge admission normally already drained the queue."""
        siada_context = context.context
        if getattr(siada_context, "runtime_session", None) is not None:
            return
        pending = getattr(siada_context, "pending_repeated_tool_reminder_items", None) or []
        try:
            await persist_pending_reminder_items(
                getattr(siada_context, "session", None), pending, "RepeatedToolReminder"
            )
        finally:
            if hasattr(siada_context, "pending_repeated_tool_reminder_items"):
                siada_context.pending_repeated_tool_reminder_items = []

    # No-op implementations for the rest of the AgentHooks contract.
    async def on_agent_start(
        self,
        context: RunContextWrapper[CodeAgentContext],
        agent: Agent[TContext],
    ) -> None:
        pass

    async def on_agent_end(
        self,
        context: RunContextWrapper[CodeAgentContext],
        agent: Agent[TContext],
        output: Any,
    ) -> None:
        pass

    async def on_tool_start(
        self,
        context: RunContextWrapper[CodeAgentContext],
        agent: Agent[TContext],
        tool: Tool,
    ) -> None:
        pass

    async def on_tool_end(
        self,
        context: RunContextWrapper[CodeAgentContext],
        agent: Agent[TContext],
        tool: Tool,
        result: str,
    ) -> None:
        pass
