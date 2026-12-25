"""
In-memory session and compaction callback for sub-agents (run_subtask).

Design
------
``InMemorySession`` - lightweight ``Session``-protocol implementation backed by
a plain list, with run-scoped input admission records kept outside that list.

Two cooperating hooks
---------------------
``make_sub_agent_session_input_callback`` - produces the ``session_input_callback``.
``make_sub_agent_compaction_filter``       - produces the ``call_model_input_filter``.

1. ``session_input_callback(history_items, new_items)``
   The framework invokes this once per run, with history and the new-turn input
   *already separated*.  Its only job is to **persist ``new_items`` into the
   session immediately** via ``session.admit_input(admission_id, new_items)``.
   This matters because the streamed filter reads ``session.get_items()`` before
   the framework's initial save; without seeding the new input
   here, the first model call of a (re-)run would not see the new input.  The
   callback returns ``history_items + new_items`` for the framework's bookkeeping
   but performs no compaction.

2. ``call_model_input_filter(data)``
   Runs before *every* model call and performs the actual compaction.  It treats
   ``session.get_items()`` as the authoritative, up-to-date context - seeded by
   the callback at run start and kept current per turn by the framework's
   per-turn ``save_result_to_session``.  When the context exceeds the token
   threshold it summarises, writes the compacted list back to the session, and
   returns it as the model input.

Why read from the session instead of ``model_data.input``
---------------------------------------------------------
The framework's RunState keeps an uncompressed full item list.  Once we compact
and write back, that list diverges from the (shorter) session.  Reading from
``session.get_items()`` instead - and seeding new input through the callback -
keeps the filter aligned with the compacted history without any fragile boundary
reconstruction (length slices, fingerprint sets, last-item anchors).

Input admission in ``add_items``
-------------------------------
The SDK still saves the original run input after the callback has admitted it.
``add_items`` suppresses only that pending input prefix, then appends the rest
of the batch. Compaction replaces context without clearing admission records,
so the SDK cannot resurrect input that has been summarized away. Ordinary
messages are never deduplicated by content; repeated messages in fork history
and distinct runs remain intact. The SDK owns per-turn output bookkeeping.
Create a fresh callback for each new logical run; reuse it only for retries of
the same input. Concurrent runs sharing one session are not supported.

Debug dump mode
---------------
When enabled (``SIADA_SUBAGENT_DUMP`` truthy, or the global ``DEBUG`` flag), the
session snapshots its items to ``<log_dir>/sub_agent_dumps/<session_id>.jsonl``
at key points (filter entry, before / after compaction).  This makes it easy to
inspect how a sub-agent's context evolves across turns and across compaction
when diagnosing problems.  Dumping is a no-op (and never raises) when disabled.
"""
from __future__ import annotations

import copy
import asyncio
import json
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional

from agents.items import TResponseInputItem
from agents.run_config import CallModelData, ModelInputData

from siada.agent_hub.coder.prompt.compact_prompt import resolve_compaction_prompt
from siada.agent_hub.context_filter.basic_compaction import recover_without_summary
from siada.agent_hub.context_filter.compaction_strategy import (
    CompactionError, CompactionResult, CompactionStrategy, raise_for_empty_summary, require_request_fits,
    retry_compaction_on_budget,
)
from siada.agent_hub.context_filter.compaction_threshold import (
    get_compaction_token_threshold,
    get_request_token_limit,
)
from siada.agent_hub.context_filter.header_summary_compaction_strategy import (
    SummarizeWithHeaderCompaction,
)
from siada.agent_hub.context_filter.malformed_tool_call_filter import (
    sanitize_malformed_tool_calls,
    should_repair_tool_call_arguments,
)
from siada.agent_hub.context_filter.request_token_estimator import _input_content_profile
from siada.agent_hub.context_filter.utils import calculate_tokens
from siada.foundation.log_context import log_fields
from siada.foundation.logging import get_log_directory, logger
from siada.provider.token_counting import token_counting_info_from_config

if TYPE_CHECKING:
    from siada.foundation.code_agent_context import CodeAgentContext
    from siada.models.model_run_config import ModelRunConfig


# ---------------------------------------------------------------------------
# Debug dump configuration
# ---------------------------------------------------------------------------
#
# Enable via either:
#   * SIADA_SUBAGENT_DUMP = 1 / true / yes / on   (explicit, takes precedence)
#   * DEBUG = 1 / true / yes                       (global debug flag fallback)
#
# Dump files live under ``<log_dir>/sub_agent_dumps/<session_id>.jsonl`` and each
# dump appends one JSON object per line:
#   {"timestamp": ..., "session_id": ..., "label": ..., "item_count": N, "items": [...]}

_DUMP_ENV = "SIADA_SUBAGENT_DUMP"
_DUMP_SUBDIR = "sub_agent_dumps"
_TRUTHY = ("1", "true", "yes", "on")


def _is_dump_enabled() -> bool:
    """Return True when sub-agent session dumping is enabled.

    ``SIADA_SUBAGENT_DUMP`` takes precedence when set; otherwise the global
    ``DEBUG`` flag is used as a fallback.
    """
    explicit = os.getenv(_DUMP_ENV)
    if explicit is not None:
        return explicit.strip().lower() in _TRUTHY
    return os.getenv("DEBUG", "False").strip().lower() in _TRUTHY


def _dump_file_path(session_id: str) -> Optional[Path]:
    """Resolve the dump file path for *session_id*, creating the dir if needed."""
    try:
        dump_dir = Path(get_log_directory()) / _DUMP_SUBDIR
        dump_dir.mkdir(parents=True, exist_ok=True)
        return dump_dir / f"{session_id}.jsonl"
    except Exception as exc:  # pragma: no cover - defensive, dumping must never crash
        logger.warning("[sub_agent_compaction_filter] failed to prepare dump dir: %s", exc)
        return None


def _dump_session_items(
    session_id: str,
    items: List[Any],
    label: str,
    *,
    include_items: bool = True,
) -> Optional[str]:
    """Append a snapshot of *items* to the session dump file.

    When *include_items* is False, only metadata (item_count, label, ...) is
    written and the full item payload is omitted.  This keeps high-frequency
    dump points (e.g. ``filter-entry``, which runs before every model call)
    lightweight while still recording that the point was reached.

    Returns the dump file path on success, or None if dumping is disabled or
    failed.  Dumping must never raise into the caller.
    """
    if not _is_dump_enabled():
        return None

    # Wrap the whole body: dumping is a debugging aid and must never raise into
    # the caller, regardless of where it fails (path resolution or file write).
    try:
        path = _dump_file_path(session_id)
        if path is None:
            return None

        record = {
            "timestamp": datetime.now().isoformat(timespec="milliseconds"),
            "session_id": session_id,
            "label": label,
            "item_count": len(items),
        }
        if include_items:
            record["items"] = items
        line = json.dumps(record, ensure_ascii=False, default=str)

        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        logger.info(
            "[sub_agent_compaction_filter] dumped %d items (label=%s) -> %s",
            len(items),
            label,
            path,
        )
        return str(path)
    except Exception as exc:  # pragma: no cover - defensive, dumping must never crash
        logger.warning(
            "[sub_agent_compaction_filter] failed to dump session items: %s", exc
        )
        return None


# ---------------------------------------------------------------------------
# Input admission normalization
# ---------------------------------------------------------------------------

def _native_input_items(items: list) -> list:
    """Ignore SDK display-only metadata when matching admitted input."""
    native = copy.deepcopy(items)
    for item in native:
        if isinstance(item, dict):
            item.pop("_agents_tool_description", None)
            item.pop("_agents_tool_title", None)
    return native


# ---------------------------------------------------------------------------
# In-memory session
# ---------------------------------------------------------------------------

class InMemorySession:
    """Lightweight in-memory Session-protocol implementation for sub-agents.

    All conversation history lives in a plain Python list - no disk I/O.
    Input admission records survive context replacement. ``add_items`` skips
    only an already admitted run-input prefix, never equal-content messages
    from unrelated writes. One logical run owns the session at a time.
    """

    # Satisfy the Session protocol (SessionSettings | None); not used at runtime.
    session_settings: Any = None

    def __init__(self) -> None:
        self.session_id: str = f"sub-agent-{uuid.uuid4().hex[:8]}"
        self._items: List[Any] = []
        self._admitted_inputs: dict[str, list] = {}
        self._pending_input_admission_id: str | None = None

    # -- Session protocol ---------------------------------------------------

    async def get_items(self, limit: int | None = None) -> list:
        """Return stored items, optionally capped to the latest *limit* entries."""
        if limit is not None:
            return copy.deepcopy(self._items[-limit:])
        return copy.deepcopy(self._items)

    async def add_items(self, items: list) -> None:
        """Accept an SDK save, skipping only its already admitted input prefix."""
        remaining = copy.deepcopy(items)
        admission_id = self._pending_input_admission_id
        consumed_input = False
        if admission_id is not None:
            admitted = self._admitted_inputs[admission_id]
            prefix = _native_input_items(remaining[:len(admitted)])
            if prefix == admitted:
                remaining = remaining[len(admitted):]
                consumed_input = True
            elif prefix and prefix[0] == admitted[0]:
                raise ValueError("SDK input persistence does not match admitted input")
        self._items.extend(remaining)
        if consumed_input:
            self._pending_input_admission_id = None

    async def pop_item(self) -> Any:
        """Remove and return the most recent item, or None if empty."""
        if not self._items:
            return None
        return self._items.pop()

    async def clear_session(self) -> None:
        """Reset context and input admissions; do not use this for compaction."""
        self._items.clear()
        self._clear_input_admissions()

    def _clear_input_admissions(self) -> None:
        """Release deduplication records after their owning runs have ended."""
        self._admitted_inputs.clear()
        self._pending_input_admission_id = None

    # -- Run input admission and compaction ---------------------------------

    async def admit_input(self, admission_id: str, items: list) -> None:
        """Admit input once per logical run and await its SDK persistence save."""
        if not admission_id:
            raise ValueError("Input admission ID must be nonempty")
        if self._pending_input_admission_id not in (None, admission_id):
            raise ValueError("A different run input is awaiting SDK persistence")
        native = _native_input_items(items)
        if admission_id in self._admitted_inputs:
            if self._admitted_inputs[admission_id] != native:
                raise ValueError("Input admission ID cannot be reused for different input")
        else:
            stored = copy.deepcopy(items)
            self._items.extend(stored)
            self._admitted_inputs[admission_id] = native
        self._pending_input_admission_id = admission_id if native else None

    async def replace_context_items(self, items: list) -> None:
        """Replace effective context without resetting input admission records."""
        self._items = copy.deepcopy(items)

    # -- Debugging ----------------------------------------------------------

    async def dump_items(self, label: str = "", *, include_items: bool = True) -> Optional[str]:
        """Dump the current session items to the debug dump file.

        This is a debugging aid: when dump mode is disabled (the default) it is
        a cheap no-op returning None.  When enabled it appends a JSON snapshot of
        the current items (tagged with *label*) and returns the dump file path.

        Args:
            label: Free-form tag describing the dump point (e.g. ``filter-entry``).
            include_items: When False, only metadata is written (no full item
                payload) - useful for high-frequency dump points.

        Returns:
            The dump file path on success, otherwise None.
        """
        if not _is_dump_enabled():
            return None
        return _dump_session_items(
            self.session_id, list(self._items), label, include_items=include_items
        )


# ---------------------------------------------------------------------------
# Hook factories
# ---------------------------------------------------------------------------

# Shared default strategy; it holds only stable prompt configuration.
_STRATEGY = SummarizeWithHeaderCompaction(compaction_prompt="generic")


def make_sub_agent_session_input_callback(session: InMemorySession):
    """Return an async ``session_input_callback`` that seeds new input into *session*.

    The framework invokes the callback once per run as
    ``callback(history_items, new_items)`` with the two lists already separated.
    Its sole responsibility is to persist ``new_items`` into the session right
    away, so the streamed filter's ``session.get_items()`` already includes this
    run's input before the SDK's initial save. Nonstreamed runs may save input
    before the filter; the same admission guard suppresses that duplicate save.

    No compaction happens here - that is the filter's job. Each factory call
    creates a logical-run identity. Reuse this callback only for retries of the
    same input; create a fresh one for a new run, even if its input is identical.

    Args:
        session: The ``InMemorySession`` tied to this sub-agent run.

    Returns:
        An async callable compatible with ``RunConfig.session_input_callback``.
    """

    admission_id = uuid.uuid4().hex

    async def _session_input_callback(
        history_items: list[TResponseInputItem],
        new_items: list[TResponseInputItem],
    ) -> list[TResponseInputItem]:
        # Seed this run's new input into the session so the filter sees it.
        await session.admit_input(admission_id, list(new_items))
        # Snapshot the seeded session state for debugging.
        await session.dump_items("session-input-callback")
        # Return the combined list for the framework's input bookkeeping.
        return list(history_items) + list(new_items)

    return _session_input_callback


def make_sub_agent_compaction_filter(
    model_run_config: "ModelRunConfig",
    session: InMemorySession,
    *,
    compaction_prompt: str | None = None,
    recent_tokens: int | None = None,
    notice_context: CodeAgentContext | None = None,
):
    """Return an async ``call_model_input_filter`` for sub-agent context compaction.

    The filter runs before every model call.  It treats ``session.get_items()``
    as the authoritative, up-to-date context: seeded by the session input
    callback at run start and kept current per turn by the framework's
    ``save_result_to_session``.  When the context exceeds the token threshold it
    summarises, writes the compacted list back to the session, and returns it as
    the model input.

    Args:
        model_run_config: Model run config (context window, model name, provider).
        session: The ``InMemorySession`` tied to this sub-agent run.
        compaction_prompt: Internal checkpoint contract override for isolated callers.
        recent_tokens: Internal retention target override for isolated callers.
        notice_context: Parent IO for legacy child contexts without their own session.

    Returns:
        An async callable compatible with ``RunConfig.call_model_input_filter``.
    """

    # Each closure owns its model-family selection; concurrent runs never change
    # the shared strategy's prompt or store request-specific context on a strategy.
    if not isinstance(compaction_prompt, str):
        compaction_prompt = None
    elif compaction_prompt not in ("generic", "gpt"):
        logger.warning("Invalid compaction_prompt; selecting from the active model family")
        compaction_prompt = None
    prompt_variant = resolve_compaction_prompt(compaction_prompt, model_run_config.model_name)
    if type(recent_tokens) is not int or recent_tokens <= 0:
        recent_tokens = None
    strategy = _STRATEGY if prompt_variant == "generic" and recent_tokens is None else SummarizeWithHeaderCompaction(
        compaction_prompt=prompt_variant,
        recent_tokens=recent_tokens,
    )

    async def _compaction_filter(data: CallModelData) -> ModelInputData:
        # The session is the source of truth for the (possibly compacted)
        # context.  Fall back to model_data.input only if the session is empty
        # (e.g. the callback was not wired), so we never send an empty input.
        effective_input: list = await session.get_items()
        if not effective_input:
            effective_input = list(data.model_data.input)

        # Sub-agents bypass the main context filter chain. Repair replayed
        # calls before counting/compaction and retain the repaired session so
        # later SDK saves cannot replay the same invalid arguments.
        if should_repair_tool_call_arguments(model_run_config.model_name):
            offload_dir = Path(get_log_directory()) / "tool_call_args" / session.session_id
            effective_input, repaired_ids = sanitize_malformed_tool_calls(
                effective_input, offload_dir
            )
            if repaired_ids:
                await session.replace_context_items(effective_input)
                logger.warning(
                    "[sub_agent_compaction_filter] session=%s repaired %d malformed tool call(s)",
                    session.session_id, len(repaired_ids),
                )

        # Snapshot the context the filter is about to evaluate.  This runs before
        # every model call, so only metadata is recorded (no full item payload)
        # to keep the dump file lightweight; the full context is captured at the
        # "after-compaction" point when compaction actually happens.
        _dump_session_items(
            session.session_id, effective_input, "filter-entry", include_items=False
        )

        counting_info = token_counting_info_from_config(model_run_config)
        original_instructions = data.model_data.instructions
        tools = getattr(getattr(data, "agent", None), "tools", None)
        context = getattr(data, "context", None)

        def fixed_overhead(instructions: str | None) -> int:
            return CompactionStrategy.calculate_fixed_overhead(context, instructions, tools, counting_info=counting_info)

        def count_instructions(instructions: str | None) -> int:
            return calculate_tokens(counting_info.model_name, instructions or "", counting_info=counting_info)

        def count_request(items: list, instruction_tokens: int, diagnostics: dict[str, Any] | None = None) -> int:
            return instruction_tokens + calculate_tokens(
                counting_info.model_name, items, tools=tools, counting_info=counting_info,
                **({"diagnostics": diagnostics} if diagnostics is not None else {}),
            )

        original_instruction_tokens = count_instructions(original_instructions)
        diagnostics: dict[str, Any] = {}
        token_count = count_request(effective_input, original_instruction_tokens, diagnostics)
        threshold = get_compaction_token_threshold(model_run_config.context_window)
        request_limit = get_request_token_limit(model_run_config.context_window)

        logger.info(
            "[sub_agent_compaction_filter] tokens=%d  threshold=%.0f  "
            "window=%d  items=%d",
            token_count,
            threshold,
            model_run_config.context_window,
            len(effective_input),
        )
        if diagnostics.get("image_estimator"):
            profile = _input_content_profile(effective_input)
            attribution = log_fields()
            logger.info(
                "[CTX-BUILD][subagent] session=%s request=%s child_session=%s protocol=%s budget_tokens=%d request_limit=%d "
                "tokenizer_source=%s user_images=%d tool_images=%d inline_image_chars=%d referenced_images=%d "
                "image_tokens=%s native_media_tokens=%d image_estimator=%s",
                attribution["sessionId"], attribution["requestId"], session.session_id, counting_info.protocol, token_count, request_limit,
                diagnostics["tokenizer_source"], profile["user_images"], profile["tool_images"],
                profile["inline_image_chars"], profile["referenced_images"], diagnostics.get("image_tokens", "unavailable"),
                diagnostics.get("native_media_tokens", 0), diagnostics["image_estimator"],
            )

        should_compact = strategy.should_compact(token_count, model_run_config)
        if not should_compact and token_count <= request_limit:
            return ModelInputData(
                input=effective_input,
                instructions=data.model_data.instructions,
            )

        logger.info(
            "[sub_agent_compaction_filter] compaction triggered: "
            "tokens=%d / window=%d (threshold=%d tokens)",
            token_count,
            model_run_config.context_window,
            threshold,
        )

        # Snapshot the full pre-compaction context.  Compaction is infrequent, so
        # recording the complete item payload here is affordable and invaluable
        # for diagnosing what got summarised away.
        _dump_session_items(session.session_id, effective_input, "before-compaction")

        from siada.services.compaction_recovery import append_runtime_snapshot, log_recovery_event, refresh_current_instructions

        overhead = fixed_overhead(original_instructions)
        stage = "strategy"
        log_recovery_event(context, "reconstruction_start", path="subagent", input_items=len(effective_input))

        async def attempt(mandatory_only: bool):
            nonlocal stage
            stage = "strategy"
            result = await strategy.compact(
                model_run_config, effective_input,
                current_instructions=original_instructions,
                fixed_overhead_tokens=overhead,
                counting_info=counting_info,
                tools=tools,
                **({"mandatory_only": True} if mandatory_only else {}),
            )
            raise_for_empty_summary(result)
            compacted = result.messages
            instructions, status = original_instructions, None
            if result.compacted:
                stage = "instructions"
                instructions, status = await refresh_current_instructions(
                    context, getattr(data, "agent", None), original_instructions,
                    refresh_memory=False, path="subagent",
                )
                stage = "snapshot"
                compacted = append_runtime_snapshot(
                    compacted, context, instructions=instructions, instruction_status=status, path="subagent",
                )
                stage = "budget"
                if tools:
                    require_request_fits(
                        count_request(compacted, count_instructions(instructions)),
                        model_run_config, subject="Restored checkpoint",
                    )
                strategy.validate_compacted_request(
                    compacted, model_run_config, fixed_overhead_tokens=fixed_overhead(instructions), counting_info=counting_info,
                    original_request_tokens=token_count, context=context, path="subagent",
                )
            return result, compacted, instructions, status

        failed = False
        basic_stats = None
        try:
            if should_compact:
                result, compacted, instructions, status = await retry_compaction_on_budget(
                    attempt, context=context, path="subagent",
                )
            else:
                result = CompactionResult(messages=effective_input, reason="request_over_budget")
        except asyncio.CancelledError:
            log_recovery_event(
                context, "reconstruction_aborted", path="subagent", status="cancelled", failed_stage=stage,
                published=False,
            )
            raise
        except Exception as exc:
            failed = True
            log_recovery_event(
                context, "reconstruction_aborted", path="subagent", status="failed", failed_stage=stage,
                error_type=type(exc).__name__, action="try_basic_compaction", published=False,
            )
            if not isinstance(exc, CompactionError):
                logger.warning("Unexpected sub-agent compaction failure: %s", type(exc).__name__)
            result = CompactionResult(messages=effective_input, reason="compaction_failed")

        if not result.compacted:
            fallback = recover_without_summary(
                effective_input, model_run_config, counting_info, tokens_before=token_count,
                fixed_overhead=overhead, instructions=original_instructions, context=context,
                path="subagent", compaction_failed=failed,
                count_request=(lambda items: count_request(items, original_instruction_tokens)) if tools else None,
            )
            if fallback is None:
                log_recovery_event(
                    context, "reconstruction_skipped", path="subagent", reason=result.reason or "unspecified_noop",
                )
                return ModelInputData(input=effective_input, instructions=original_instructions)
            compacted, basic_stats = fallback
            instructions, status = original_instructions, None

        # Preserve input admission records so a later SDK save cannot resurrect
        # original input that this compaction removed or summarized.
        log_recovery_event(
            context, "context_commit_start", path="subagent", output_items=len(compacted), instruction_status=status,
        )
        try:
            await session.replace_context_items(compacted)
        except BaseException as error:
            log_recovery_event(
                context, "context_commit_aborted", path="subagent",
                status="cancelled" if isinstance(error, asyncio.CancelledError) else "failed",
                error_type=type(error).__name__, publication="unconfirmed",
            )
            raise
        log_recovery_event(context, "context_committed", path="subagent", status="committed", output_items=len(compacted))
        if basic_stats is not None:
            basic_stats.notify_committed(context, path="subagent", notice_context=notice_context)

        # Snapshot the compacted session state.
        await session.dump_items("after-compaction")

        logger.info(
            "[sub_agent_compaction_filter] compacted %d items -> %d items",
            len(effective_input),
            len(compacted),
        )

        return ModelInputData(
            input=compacted,
            instructions=instructions,
        )

    return _compaction_filter
