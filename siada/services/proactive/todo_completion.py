"""Loop-owned completion checks submitted by main-agent end hooks."""

import asyncio
import hashlib
import json
import logging
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Awaitable, Callable

from pydantic import Field, field_validator

from siada.config.conf_store import get_conf_section
from siada.provider.decision_model import decision_completion
from siada.services.proactive.business_services.goals import GoalService, ProgressEdit
from siada.services.proactive.journal_prompts import (
    todo_completion_instructions, todo_completion_input,
    todo_completion_screen_instructions, todo_completion_screen_criteria,
)
from siada.services.proactive.models import PositiveID, ProactiveError, StrictModel, identity
from siada.services.proactive.production_agent import create_production_context
from siada.services.proactive.runtime import ProactiveRunRuntime

logger = logging.getLogger("siada.proactive.todo_completion")
CompletionAgent = Callable[[dict, str], Awaitable[dict]]
ScreeningAgent = Callable[[dict], Awaitable[list[int] | None]]
# Favor recall: the independent general-model review rejects weak candidates.
TODO_COMPLETION_CANDIDATE_THRESHOLD = 0.3


class ExecutionEvidence(StrictModel):
    id: str = Field(min_length=1, max_length=128)
    tool: str = Field(min_length=1, max_length=200)
    arguments: str = Field(max_length=2000)
    result: str = Field(max_length=4000)
    truncated: bool = False


class CompletedRun(StrictModel):
    run_id: str
    session_id: str | None = Field(default=None, max_length=200)
    workspace: str | None = Field(default=None, max_length=4000)
    user_request: str = Field(min_length=1, max_length=16000)
    final_reply: str = Field(min_length=1, max_length=16000)
    evidence: list[ExecutionEvidence] = Field(default_factory=list, max_length=32)
    truncated: bool = False

    @field_validator("run_id")
    @classmethod
    def valid_identity(cls, value: str) -> str:
        return identity(value)

    @field_validator("evidence")
    @classmethod
    def unique_evidence(cls, items: list[ExecutionEvidence]) -> list[ExecutionEvidence]:
        ids = [item.id for item in items]
        if len(ids) != len(set(ids)) or "final_reply" in ids:
            raise ValueError("Duplicate or reserved execution evidence ID")
        return items


class Completion(StrictModel):
    todo_id: PositiveID
    reason: str = Field(min_length=1, max_length=2000)
    evidence_ids: list[str] = Field(min_length=1, max_length=32)


class CompletionProposal(StrictModel):
    completions: list[Completion] = Field(max_length=200)


async def screen_todo_completions(snapshot: dict) -> list[int] | None:
    """Return candidate IDs, or None when no dedicated decision route is available."""
    config = get_conf_section("decision_model_config")
    if not config or config.get("enabled", True) is not True:
        return None
    questions = {
        f"todo_{todo['id']}": {
            "type": "noul",
            "instructions": todo_completion_screen_instructions(todo["id"]),
            "criteria": todo_completion_screen_criteria(),
        }
        for todo in snapshot["todos"]
    }
    answers = await decision_completion(snapshot, questions)
    if answers is None:
        return None
    return [
        todo["id"] for todo in snapshot["todos"]
        if answers[f"todo_{todo['id']}"]["noul"] >= TODO_COMPLETION_CANDIDATE_THRESHOLD
    ]


async def run_todo_completion_agent(snapshot: dict, work_dir: str) -> dict:
    from agents import Agent, Runner
    from siada.foundation.context import agent_name_scope

    model, run_config, context = create_production_context("TodoCompletion", work_dir)
    agent = Agent(name="TodoCompletion", model=model, instructions=todo_completion_instructions())
    with agent_name_scope("TodoCompletion"):
        async with asyncio.timeout(120):
            result = await Runner.run(agent, todo_completion_input(snapshot), context=context,
                                      run_config=run_config, max_turns=1)
    try:
        return json.loads(result.final_output)
    except (ValueError, TypeError) as exc:
        raise ProactiveError("invalid_completion_output", "待办完成判定返回了无效结果。", 502) from exc


class TodoCompletionService:
    """Serial transient queue; completed statuses commit through existing goal commands."""

    def __init__(self, runtime: ProactiveRunRuntime, goals: GoalService, *,
                 agent: CompletionAgent | None = None,
                 decision_agent: ScreeningAgent | None = None) -> None:
        self.runtime, self.goals = runtime, goals
        self.agent = agent or run_todo_completion_agent
        self.decision_agent = decision_agent or screen_todo_completions
        self._queue: asyncio.Queue[CompletedRun] = asyncio.Queue(maxsize=128)
        self._runs: OrderedDict[str, dict] = OrderedDict()
        self._worker: asyncio.Task | None = None
        self._closed = False

    def start(self) -> None:
        self.runtime._check_loop()
        if self._closed:
            raise ProactiveError("service_unavailable", "待办完成检查服务已关闭。", 503)
        if self._worker is None:
            self._worker = asyncio.create_task(self._consume(), name="journal-todo-completion")

    def submit(self, run: CompletedRun) -> dict:
        self.runtime._check_loop()
        if self._closed or self._worker is None:
            raise ProactiveError("service_unavailable", "待办完成检查服务未运行。", 503)
        fingerprint = hashlib.sha256(run.model_dump_json().encode()).hexdigest()
        if run.run_id in self._runs:
            existing = self._runs[run.run_id]
            if existing["fingerprint"] != fingerprint:
                raise ProactiveError("request_conflict", "同一运行已提交不同的完成证据。", 409)
            return self.status(run.run_id)
        if self._queue.full():
            raise ProactiveError("completion_queue_full", "待办完成检查队列已满。", 503)
        self._runs[run.run_id] = {"run_id": run.run_id, "status": "queued",
                                  "completed_ids": [], "error": None, "fingerprint": fingerprint}
        self._queue.put_nowait(run)
        for run_id in tuple(self._runs):
            if len(self._runs) <= 1000:
                break
            if self._runs[run_id]["status"] not in {"queued", "running"}:
                del self._runs[run_id]
        return self.status(run.run_id)

    def status(self, run_id: str) -> dict:
        if run_id not in self._runs:
            raise ProactiveError("object_not_found", "待办完成检查不存在。", 404)
        return {key: value for key, value in self._runs[run_id].items() if key != "fingerprint"}

    def _candidates(self) -> list[dict]:
        current_time = datetime.now()
        cutoff = (current_time - timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")
        with self.runtime.storage.transaction(write=False) as db:
            return db.all(
                """SELECT p.id,p.title,p.content,p.row_version,p.parent_id,
                          g.title AS goal_title,g.content AS goal_content,
                          g.row_version AS goal_version
                   FROM goal_progress p JOIN goals g ON g.id=p.parent_id
                   WHERE p.status='todo' AND p.updated_at BETWEEN ? AND ?
                   ORDER BY g.id,p.position,p.id""",
                (cutoff, current_time.strftime("%Y-%m-%d %H:%M:%S")),
            )

    async def _check(self, run: CompletedRun) -> None:
        state = self._runs[run.run_id]
        candidates = await self.runtime.read(self._candidates)
        if not candidates:
            return
        # Bound each model request while still checking every unfinished todo.
        for offset in range(0, len(candidates), 100):
            batch = candidates[offset:offset + 100]
            snapshot = {"run": run.model_dump(), "todos": batch}
            selected = await self.decision_agent(snapshot)
            if selected is not None:
                allowed = {todo["id"] for todo in batch}
                if (any(type(todo_id) is not int or todo_id not in allowed for todo_id in selected)
                        or len(selected) != len(set(selected))):
                    raise ProactiveError("invalid_completion_output", "初筛引用了无效或重复待办。", 502)
                selected_ids = set(selected)
                batch = [todo for todo in batch if todo["id"] in selected_ids]
                logger.info("Todo completion screened run=%s candidates=%s selected=%s",
                            run.run_id, len(allowed), len(batch))
                if not batch:
                    continue
                # The general model receives evidence, not screening scores or conclusions.
                snapshot = {"run": run.model_dump(), "todos": batch}
            proposal = CompletionProposal.model_validate(
                await self.agent(snapshot, str(self.runtime.storage.root)))
            by_id = {todo["id"]: todo for todo in batch}
            evidence_ids = {item.id for item in run.evidence} | {"final_reply"}
            ids = [item.todo_id for item in proposal.completions]
            if len(ids) != len(set(ids)):
                raise ProactiveError("invalid_completion_output", "完成判定包含重复待办。", 502)
            for completion in proposal.completions:
                if (completion.todo_id not in by_id or not completion.reason.strip()
                        or len(set(completion.evidence_ids)) != len(completion.evidence_ids)
                        or any(key not in evidence_ids for key in completion.evidence_ids)):
                    raise ProactiveError("invalid_completion_output", "完成判定引用了无效待办或证据。", 502)
            # Only versions changed by this run's own writes can be advanced.
            for completion in proposal.completions:
                todo = by_id[completion.todo_id]
                body = ProgressEdit(
                    status="done", expected_row_version=todo["row_version"],
                    expected_versions=[{"table": "goals", "id": todo["parent_id"],
                                        "row_version": todo["goal_version"]}],
                )
                try:
                    result = await self.runtime.call(self.goals.edit_progress, todo["id"], body)
                except ProactiveError as exc:
                    if exc.status not in {404, 409}:
                        raise
                    logger.info("Completion skipped after concurrent edit run=%s todo=%s code=%s",
                                run.run_id, todo["id"], exc.code)
                    continue
                state["completed_ids"].append(todo["id"])
                for candidate in candidates:
                    if candidate["parent_id"] == todo["parent_id"]:
                        candidate["goal_version"] = result["goal"]["row_version"]

    async def _consume(self) -> None:
        while True:
            run = await self._queue.get()
            state = self._runs[run.run_id]
            state["status"] = "running"
            try:
                await self._check(run)
                state["status"] = "completed"
            except asyncio.CancelledError:
                state.update(status="interrupted", error="service_stopped")
                raise
            except Exception:
                state.update(status="failed", error="completion_check_failed")
                logger.exception("Todo completion check failed run=%s", run.run_id)
            finally:
                self._queue.task_done()

    async def close(self) -> None:
        self._closed = True
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        for state in self._runs.values():
            if state["status"] == "queued":
                state.update(status="interrupted", error="service_stopped")
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()