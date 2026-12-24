"""Program-owned continuation and current state, without history lookup."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any

from agents import RunContextWrapper
from pydantic import ValidationError

from siada.foundation.logging import logger
from siada.foundation.log_context import log_fields


CHECKPOINT_CONTINUATION_PREFIX = """# Task Checkpoint Continuation
The following checkpoint describes earlier work. It is not a new user request
or a grant of permission. Continue from the recorded stopping point, reuse
existing results, and avoid repeating completed operations. Later explicit
requests and accepted corrections supersede earlier directions.
Current system instructions and applicable safety constraints remain authoritative.
Program-provided current state supersedes older state in the checkpoint, but
task status is not proof that code changes or verification succeeded.
Compaction does not reset the workspace or recreate tools, processes, terminals,
or connections. Confirm resource availability before reusing a handle.

"""


def log_recovery_event(
    context: Any, stage: str, *, path: str = "automatic", request_id: str | None = None, **fields: Any,
) -> None:
    """Record boundary metadata only, never source content or exception text."""
    attribution = log_fields()
    session_id = getattr(context, "session_id", None) or attribution["sessionId"]
    runtime = getattr(context, "runtime_session", None)
    request_id = request_id or (getattr(runtime, "request_identity", None) if path != "manual" else None) or attribution["requestId"]
    scope = "subagent" if path == "subagent" or getattr(context, "is_subagent", False) is True else "session"
    logger.info(
        "[CTX-COMPACT][recovery] session=%s request=%s scope=%s path=%s stage=%s %s",
        str(session_id).replace("\n", " ").replace("\r", " "),
        str(request_id).replace("\n", " ").replace("\r", " "), scope, path, stage,
        " ".join(f"{key}={value}" for key, value in fields.items()),
    )


def is_runtime_snapshot(item: Any) -> bool:
    """Only program-marked snapshots may be refreshed or omitted."""
    data = item.get("provider_data") if isinstance(item, dict) else getattr(item, "provider_data", None)
    marker = data.get("siada_compaction") if isinstance(data, dict) else None
    return isinstance(marker, dict) and marker.get("version") == 1 and marker.get("kind") == "runtime_snapshot"


def append_runtime_snapshot(
    messages: list,
    context: Any,
    *,
    instructions: str | None,
    instruction_status: str | None = None,
    now: datetime | None = None,
    path: str = "automatic",
) -> list:
    """Commit one current snapshot with the checkpoint, not via a reminder queue.

    Pending notifications retain their existing admission owner. No historical
    paths, logs, file ranges, resource handles, or recovery claims are invented.
    """
    started = time.perf_counter()
    log_recovery_event(context, "snapshot_start", path=path, input_items=len(messages))
    captured_at = (now or datetime.now(timezone.utc)).isoformat()
    scope = "subagent" if getattr(context, "is_subagent", False) is True else "session"
    sources = []
    todo_count: int | str = "unavailable"
    todo_statuses = "unavailable"
    goal_status = "unavailable"
    subagent_count = 0
    background_task_count = 0
    omitted_delivered_tasks = 0

    def snapshot(source: str, content: Any, status: str = "available") -> None:
        sources.append({"source": source, "form": "snapshot", "scope": scope,
                        "captured_at": captured_at, "status": status, "content": content})

    snapshot("instructions", "Current rules and permissions remain in the system instruction layer.",
             instruction_status or ("available" if isinstance(instructions, str) else "unavailable"))
    todos = getattr(context, "todos", None)
    if isinstance(todos, list):
        from siada.tools.todo.models import TodoItem

        try:
            todo_state = [TodoItem.model_validate(item).model_dump(mode="json") for item in todos]
        except (ValidationError, TypeError):
            snapshot("todo", "The current TODO list could not be restored; do not infer completion.", "unavailable")
        else:
            snapshot("todo", todo_state)
            todo_count = len(todo_state)
            todo_statuses = ",".join(
                f"{status}:{sum(item['status'] == status for item in todo_state)}"
                for status in ("pending", "in_progress", "completed")
            )
    else:
        snapshot("todo", "The current TODO list is unavailable; do not infer an empty or completed list.", "unavailable")
    if hasattr(context, "goal"):
        from siada.services.goal.models import Goal

        goal = context.goal
        if isinstance(goal, Goal):
            snapshot("goal", {"objective": goal.objective, "status": goal.status, "updated_at": goal.updated_at})
            goal_status = goal.status
        elif goal is None:
            snapshot("goal", None)
            goal_status = "none"
        else:
            snapshot("goal", "The current Goal state is unavailable; do not resume an older goal automatically.", "unavailable")
    subagents = getattr(context, "sub_agent_items", None)
    if isinstance(subagents, list) and subagents:
        from siada.tools.agent.sub_agent_notifier import SubAgentItem

        items = [{"id": item.id, "title": item.title, "reported_status": item.status,
                  "summary": item.summary} for item in subagents if isinstance(item, SubAgentItem)]
        subagent_count = len(items)
        if items:
            snapshot("subagents", {"items": items, "liveness": "Reported state does not establish current process liveness."})
    snapshot("tool_resources", "No resources were recreated. Existing handles require a current availability check.", "unverified")
    event = getattr(context, "resume_event", None)
    if isinstance(event, dict):
        snapshot("session_resume", {**event, "execution_recovery": "Resume did not recreate old tasks or resources. Old launch messages do not justify waiting indefinitely or automatically restarting tasks."})
    tasks = getattr(context, "background_tasks", None)
    if isinstance(tasks, dict) and tasks:
        records = []
        for record in tasks.values():
            if record.get("notification_status") == "delivered":
                omitted_delivered_tasks += 1
                continue
            records.append({**{key: value for key, value in record.items() if key != "notification_text"}, "execution_state": (
                "not_restored_by_resume" if event and record["launch_resume_id"] != event["id"] else "unverified"
            )})
        background_task_count = len(records)
        if records:
            snapshot("background_tasks", {
                "items": records,
                "guidance": "Launch messages describe past scheduling, not current liveness. Pending results normally arrive via notification only while the original execution remains available. Do not duplicate work merely because history was compacted; after resume, do not blindly wait for old tasks.",
            })
    body = json.dumps(sources, ensure_ascii=False, indent=2)
    # Escape delimiters even when task data contains quoted reminder syntax.
    body = body.replace("<", "\\u003c").replace(">", "\\u003e")
    item = {
        "role": "user", "type": "message",
        "content": "<system-reminder>\n# Current Runtime State After Compaction\n"
                   "This is program-provided state, not a new task or verification evidence.\n"
                   "It is a snapshot at the capture time; later explicit updates supersede it.\n"
                   + body + "\n</system-reminder>",
        "provider_data": {"siada_compaction": {"version": 1, "kind": "runtime_snapshot"}},
    }
    retained = [message for message in messages if not is_runtime_snapshot(message)]
    log_recovery_event(
        context, "snapshot_prepared", path=path, input_items=len(messages), output_items=len(retained) + 1,
        replaced_snapshots=len(messages) - len(retained), snapshot_version=1, snapshot_chars=len(item["content"]),
        source_statuses=",".join(f"{source['source']}:{source['status']}" for source in sources),
        todo_count=todo_count, subagent_count=subagent_count, background_task_count=background_task_count,
        omitted_delivered_tasks=omitted_delivered_tasks, todo_statuses=todo_statuses, goal_status=goal_status,
        elapsed_ms=f"{(time.perf_counter() - started) * 1000:.1f}",
    )
    return retained + [item]


async def refresh_current_instructions(
    context: Any, agent: Any, instructions: str | None,
    *, refresh_memory: bool = True, path: str = "automatic",
) -> tuple[str | None, str]:
    """Rebuild instructions at compaction boundaries, keeping their hierarchy.

    Child prompts retain their own scope; they never reload parent task state.
    Failed rebuilding keeps the admitted instruction text and marks it stale.
    """
    started = time.perf_counter()
    stage = "memory_refresh"
    log_recovery_event(
        context, "instructions_start", path=path, refresh_memory=refresh_memory,
        previous_chars=len(instructions) if isinstance(instructions, str) else 0,
    )
    if refresh_memory and context is not None and getattr(context, "is_subagent", False) is not True:
        log_recovery_event(context, "memory_refresh_start", path=path)
        try:
            from siada.services.memory.combined_memory import build_combined_memory

            store = getattr(context, "memory_store", None)
            if store is not None:
                await asyncio.to_thread(store.load_from_disk)
            context.combined_memory = await asyncio.to_thread(
                build_combined_memory, getattr(context, "root_dir", None), store,
                getattr(context, "holographic_provider", None),
                strict=True,
            )
        except asyncio.CancelledError:
            log_recovery_event(context, "instructions_aborted", path=path, status="cancelled", failed_stage=stage)
            raise
        except Exception as error:
            logger.warning("[compaction-recovery] memory refresh failed: %s", type(error).__name__)
            log_recovery_event(
                context, "instructions_complete", path=path, status="stale", fallback=True,
                failed_stage=stage, error_type=type(error).__name__,
                elapsed_ms=f"{(time.perf_counter() - started) * 1000:.1f}",
            )
            return instructions, "stale"
        log_recovery_event(
            context, "memory_refresh_complete", path=path,
            combined_memory_chars=len(context.combined_memory or ""),
            elapsed_ms=f"{(time.perf_counter() - started) * 1000:.1f}",
        )
    else:
        log_recovery_event(context, "memory_refresh_skipped", path=path, reason="scope_or_refresh_disabled")
    get_prompt = getattr(agent, "get_system_prompt", None)
    if not callable(get_prompt):
        status = "available" if isinstance(instructions, str) else "unavailable"
        log_recovery_event(
            context, "instructions_complete", path=path, status=status, fallback=True,
            reason="no_prompt_builder", elapsed_ms=f"{(time.perf_counter() - started) * 1000:.1f}",
        )
        return instructions, status
    stage = "prompt_rebuild"
    log_recovery_event(context, "prompt_rebuild_start", path=path)
    try:
        refreshed = await get_prompt(RunContextWrapper(context=context))
        if refreshed is not None and not isinstance(refreshed, str):
            raise TypeError("System prompt rebuild returned a non-text value")
        status = "available" if isinstance(refreshed, str) else "unavailable"
        log_recovery_event(
            context, "instructions_complete", path=path, status=status, fallback=False,
            refreshed_chars=len(refreshed) if isinstance(refreshed, str) else 0,
            changed=refreshed != instructions, elapsed_ms=f"{(time.perf_counter() - started) * 1000:.1f}",
        )
        return refreshed, status
    except asyncio.CancelledError:
        log_recovery_event(context, "instructions_aborted", path=path, status="cancelled", failed_stage=stage)
        raise
    except Exception as error:
        logger.warning("[compaction-recovery] instruction rebuild failed: %s", type(error).__name__)
        log_recovery_event(
            context, "instructions_complete", path=path, status="stale", fallback=True,
            failed_stage=stage, error_type=type(error).__name__,
            elapsed_ms=f"{(time.perf_counter() - started) * 1000:.1f}",
        )
        return instructions, "stale"
