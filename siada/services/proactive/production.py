"""Direct record dispatch with sequential, daemon-owned application production."""

import asyncio
import hashlib
import logging
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass, field
from time import perf_counter
from uuid import uuid4

from pydantic import Field

from siada.foundation.log_context import log_scope
from siada.services.proactive.application_database import ApplicationDatabase
from siada.services.proactive.business_services.goals import GoalService
from siada.services.proactive.business_services.production import (
    claim_generation, confirm_completed_generation, finish_generation, pending_generation,
    production_snapshot, renew_generation, todo_sources,
)
from siada.services.proactive.models import (
    IMPORT_TEXT_LIMIT, Body, Entry, PositiveID, ProactiveError, StrictModel, encode, is_long_topic_note,
)
from siada.services.proactive.production_agent import run_production_agent
from siada.services.proactive.production_memory_agent import (
    MEMORY_SEARCH_TIMEOUT_SECONDS, run_production_memory_agent,
)
from siada.services.proactive.production_logging import (
    application_file_changes, application_file_snapshot, production_event, production_result,
)
from siada.services.proactive.production_prompts import topic_task, goal_task, review_task
from siada.services.proactive.reviews import DailyReviewGenerate, ReviewGenerate, ReviewService, period
from siada.services.proactive.journal_prompts import (
    linked_topic_edit_task, monthly_review_task, record_edit_task, topic_supplement_task, weekly_review_task,
)
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.business_services.topics import TopicService, TopicSupplement

logger = logging.getLogger("siada.daemon.proactive.production")
TRIGGER_REASONS = ("record_persisted",)
GENERATION_SCAN_SECONDS = 15


class Note(StrictModel):
    id: PositiveID
    record_type: str
    content: str = Field(min_length=1, max_length=IMPORT_TEXT_LIMIT)
    tags: list[str]
    images: list[str] = Field(default_factory=list, exclude=True)
    occurred_time: str | None = None
    important: bool = False
    important_meaning: Body = ""
    recording_session_path: str | None = None
    create_time: str | None = None


class TriggerContent(StrictModel):
    type: str
    content: list[Note]
    previous_content: str | None = Field(default=None, max_length=IMPORT_TEXT_LIMIT, exclude_if=lambda value: value is None)


class Trigger(StrictModel):
    trigger_reason: str
    trigger_content: TriggerContent

    def checked(self) -> "Trigger":
        if self.trigger_reason not in TRIGGER_REASONS or self.trigger_content.type != "user_note":
            raise ProactiveError("invalid_trigger", "Unknown trigger reason or content type.")
        if self.trigger_reason == "record_persisted" and not self.trigger_content.content:
            raise ProactiveError("invalid_trigger", "Record notification requires at least one note.")
        ids = [note.id for note in self.trigger_content.content]
        if len(ids) != len(set(ids)):
            raise ProactiveError("invalid_trigger", "Duplicate trigger notes.")
        if self.trigger_content.previous_content is not None and len(ids) != 1:
            raise ProactiveError("invalid_trigger", "An edit notification requires exactly one note.")
        for note in self.trigger_content.content:
            Entry(content=note.content, tags=note.tags)
            if note.record_type not in {"raw", "organized"}:
                raise ProactiveError("invalid_trigger", "Unknown record type.")
        return self


class ProductionStrategy(ABC):
    application_type: str
    content_types = ("user_note",)
    trigger_reasons = ("record_persisted",)

    @property
    def strategy_id(self) -> str:
        return type(self).__name__

    @abstractmethod
    def task_instructions(self) -> str:
        raise NotImplementedError

    def build_task(self, trigger: Trigger) -> dict:
        instructions = self.task_instructions()
        if trigger.trigger_content.previous_content is not None:
            instructions += "\n\n" + record_edit_task()
        return {"strategy": self.strategy_id, "application_type": self.application_type,
                "instructions": instructions, **trigger.model_dump()}


class TopicStrategy(ProductionStrategy):
    application_type = "topic"

    def task_instructions(self) -> str:
        return topic_task()


class GoalStrategy(ProductionStrategy):
    application_type = "goal"

    def task_instructions(self) -> str:
        return goal_task()


class ReviewStrategy(ProductionStrategy):
    application_type = "review"
    trigger_reasons = ()

    def task_instructions(self) -> str:
        return review_task()


@dataclass
class ProductionExecution:
    run: dict
    log_details: dict = field(default_factory=dict)


@dataclass
class ProductionMemoryContext:
    """Share preparation and stage dependencies across one notification's runs."""
    reference: dict | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    goal_runs: tuple[dict, ...] = ()
    runs: tuple[dict, ...] = ()


class ProductionEngine:
    def __init__(self, runtime: ProactiveRunRuntime, goals: GoalService, *, agent=None, strategies=None,
                 memory_agent=None, profile_reader=None) -> None:
        self.runtime, self.storage, self.goals = runtime, runtime.storage, goals
        self.agent = agent or run_production_agent
        self.memory_agent = memory_agent or run_production_memory_agent
        self.profile_reader = profile_reader
        self.reviews = ReviewService(self.storage)
        self.strategies: dict[str, ProductionStrategy] = {}
        self._queue: asyncio.Queue[list[str]] = asyncio.Queue()
        self._runs: OrderedDict[str, dict] = OrderedDict()
        # Sibling strategy IDs point to the same context; eviction releases only that ID's reference.
        self._memory_contexts: dict[str, ProductionMemoryContext] = {}
        self._worker: asyncio.Task | None = None
        self._recovery_worker: asyncio.Task | None = None
        self._closed = False
        self._review_waiters: dict[str, asyncio.Future] = {}
        self._manual_review_runs: dict[tuple[str, str], str] = {}
        for strategy in strategies if strategies is not None else (GoalStrategy(), TopicStrategy(), ReviewStrategy()):
            self.register(strategy)
        goals.journal.production = self

    def register(self, strategy: ProductionStrategy) -> None:
        if not isinstance(strategy, ProductionStrategy) or strategy.strategy_id in self.strategies:
            raise ValueError("Invalid or duplicate production strategy")
        if not strategy.content_types or set(strategy.content_types) - {"user_note"}:
            raise ValueError("Unknown strategy content type")
        if getattr(strategy, "application_type", None) not in {"topic", "goal", "review"}:
            raise ValueError("Unknown strategy application type")
        if strategy.application_type == "review":
            if strategy.trigger_reasons:
                raise ValueError("Review strategies require manual submission")
        elif not strategy.trigger_reasons or set(strategy.trigger_reasons) - set(TRIGGER_REASONS):
            raise ValueError("Unknown strategy trigger reason")
        self.strategies[strategy.strategy_id] = strategy
        production_event("strategy_registered", task={"strategy": strategy.strategy_id},
                         application_type=strategy.application_type,
                         trigger_reasons=list(strategy.trigger_reasons))

    def start(self, *, recover_pending: bool = False) -> None:
        self.runtime._check_loop()
        if self._closed:
            raise ProactiveError("service_unavailable", "生产引擎已关闭。", 503)
        if self._worker is None:
            self._worker = asyncio.create_task(self._consume(), name="proactive-production")
            production_event("engine_started", strategies=list(self.strategies))
        if recover_pending and self._recovery_worker is None:
            self._recovery_worker = asyncio.create_task(self._recover_pending(), name="proactive-production-recovery")

    async def close(self) -> None:
        self.runtime._check_loop()
        self._closed = True
        if self._recovery_worker:
            self._recovery_worker.cancel()
            await asyncio.gather(self._recovery_worker, return_exceptions=True)
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        self._memory_contexts.clear()
        for run in self._runs.values():
            if run["status"] in {"queued", "running"}:
                run.update(status="interrupted", error="service_stopped")
        for run_id, waiter in self._review_waiters.items():
            if not waiter.done():
                waiter.set_result((deepcopy(self._runs[run_id]), None))
        self._review_waiters.clear()
        self._manual_review_runs.clear()

    async def _recover_pending(self) -> None:
        while True:
            try:
                before = None
                while True:
                    await self._queue.join()
                    entries = await self.runtime.read(pending_generation, self.storage, before)
                    if not entries:
                        break
                    last = entries[-1]
                    before = (last["create_time"], last["id"])
                    pending_recordings = await self.runtime.read(self.storage.pending_entry_ids)
                    for entry in entries:
                        if entry["id"] in pending_recordings:
                            continue
                        try:
                            await self.trigger("record_persisted", {"type": "user_note", "content": [entry]},
                                               recover_pending=True)
                        except ProactiveError as exc:
                            if exc.code not in {"record_not_ready", "stale_source"}:
                                raise
            except Exception:
                logger.exception("Could not recover pending application generation")
            await asyncio.sleep(GENERATION_SCAN_SECONDS)

    async def trigger(self, trigger_reason: str, trigger_content: dict | str, *,
                      recover_pending: bool = False) -> list[str]:
        """Accept finalized record JSON directly, without a durable task intermediary."""
        import json

        self.runtime._check_loop()
        if self._closed:
            raise ProactiveError("service_unavailable", "生产引擎已关闭。", 503)
        if isinstance(trigger_content, str):
            trigger_content = json.loads(trigger_content)
        trigger = Trigger(trigger_reason=trigger_reason, trigger_content=trigger_content).checked()

        def normalize():
            with self.storage.transaction(write=False) as db:
                notes = []
                for note in trigger.trigger_content.content:
                    row = db.one("SELECT e.* FROM entries e WHERE e.id=?", (note.id,))
                    if row is None or note.id in self.storage.pending_entry_ids():
                        raise ProactiveError("record_not_ready", "记录尚未完成整理或已删除。", 409)
                    entry = self.storage._decode(row, "entries")
                    if any(getattr(note, key) != entry[key] for key in note.model_fields_set):
                        raise ProactiveError("stale_source", "触发记录已更新。", 409)
                    notes.append(Note.model_validate(entry))
                return Trigger(trigger_reason=trigger_reason,
                               trigger_content=trigger.trigger_content.model_copy(update={"content": notes}))

        trigger = await self.runtime.read(normalize)
        identity = trigger.model_dump()
        if "previous_content" in identity["trigger_content"]:
            # A repeat save of the same current entry reuses the first edit's task and comparison.
            identity["trigger_content"]["previous_content"] = None
        key = encode(identity)
        ids, pending = [], []
        for strategy in sorted(self.strategies.values(), key=lambda strategy: strategy.application_type != "goal"):
            if trigger_reason not in strategy.trigger_reasons or trigger.trigger_content.type not in strategy.content_types:
                continue
            task = strategy.build_task(trigger)
            run_id = "production-" + hashlib.sha256((key + strategy.strategy_id).encode()).hexdigest()
            if run_id not in self._runs:
                self._runs[run_id] = {"run_id": run_id, "request_id": run_id, "kind": "production",
                                     "status": "queued", "input": {"task": task, "attempts": 0},
                                     "result": None, "error": None}
                pending.append(run_id)
            elif recover_pending and self._runs[run_id]["status"] in {"failed", "interrupted"}:
                self._runs[run_id].update(status="queued", error=None, error_message=None)
                pending.append(run_id)
            ids.append(run_id)
            production_event("strategy_matched", self._runs[run_id],
                             queue_status="staged" if run_id in pending else "existing")
        if pending:
            shared_memory = next((self._memory_contexts[i] for i in ids if i in self._memory_contexts),
                                 ProductionMemoryContext())
            shared_memory.runs = tuple(self._runs[i] for i in ids)
            shared_memory.goal_runs = tuple(
                self._runs[i] for i in ids if self._runs[i]["input"]["task"]["application_type"] == "goal")
            for run_id in pending:
                self._memory_contexts[run_id] = shared_memory
            self._queue.put_nowait(pending)
        elif recover_pending and ids and all(self._runs[i]["status"] == "succeeded" for i in ids):
            for note in trigger.trigger_content.content:
                await self.runtime.call(confirm_completed_generation, self.storage, note.model_dump())
        self._evict_runs()
        self.start()
        production_event("dispatch_committed", task=trigger.model_dump(), run_ids=ids)
        return ids

    def _evict_runs(self) -> None:
        """Bound completed automatic and manual receipts with the same retention policy."""
        for run_id in list(self._runs):
            if len(self._runs) <= 1000:
                break
            if self._runs[run_id]["status"] not in {"queued", "running"}:
                del self._runs[run_id]
                self._memory_contexts.pop(run_id, None)

    def run(self, run_id: str) -> dict:
        self.runtime._check_loop()
        if run_id not in self._runs:
            raise ProactiveError("not_found", "当前进程中没有该生产任务，请重新提交记录。", 404)
        return deepcopy(self._runs[run_id])

    async def submit_topic_supplement(self, topic_id: int, body: TopicSupplement) -> dict:
        """Queue topic feedback directly on the existing production worker."""
        self.runtime._check_loop()
        if self._closed:
            raise ProactiveError("service_unavailable", "生产引擎已关闭。", 503)
        queued = any(run["status"] in {"queued", "running"}
                     and run["input"]["task"].get("target_topic", {}).get("id") == topic_id
                     for run in self._runs.values())
        current = await self.runtime.read(TopicService(self.storage).prepare_supplement, topic_id, body, queued)
        if self._closed:
            raise ProactiveError("service_unavailable", "生产引擎已关闭。", 503)
        run_id = f"production-{uuid4().hex}"
        task = {
            "strategy": "TopicStrategy", "application_type": "topic",
            "instructions": topic_supplement_task(), "trigger_reason": "topic_supplement",
            "trigger_content": {"type": "topic_feedback", "content": [], "feedback": body.content},
            "target_topic": {"id": topic_id, "name": current["topic"]["name"]},
        }
        self._runs[run_id] = {
            "run_id": run_id, "request_id": run_id, "kind": "production",
            "status": "queued", "input": {"task": task, "attempts": 0},
            "result": None, "error": None,
        }
        self._queue.put_nowait([run_id])
        self._evict_runs()
        self.start()
        return {"run_id": run_id, "status": "queued"}

    def topic_supplement_runs(self, topic_id: int) -> list[dict]:
        """Read ordered receipts from the same process-local production queue."""
        self.runtime._check_loop()
        return [
            {key: run.get(key) for key in ("run_id", "status", "error", "error_message")}
            for run in self._runs.values()
            if run["input"]["task"].get("target_topic", {}).get("id") == topic_id
        ]

    async def submit_review(self, body: DailyReviewGenerate | ReviewGenerate) -> dict:
        """Submit a calendar selection to the same worker used by record notifications."""
        self.runtime._check_loop()
        if self._closed:
            raise ProactiveError("service_unavailable", "生产引擎已关闭。", 503)
        kind = "daily" if isinstance(body, DailyReviewGenerate) else body.review_type
        start, _ = period(kind, body.date)
        key = (kind, start)
        if key in self._manual_review_runs:
            raise ProactiveError("generation_running", "这一周期正在生成，请稍候。", 409)
        prepare = self.reviews.prepare_daily if kind == "daily" else self.reviews.prepare_summary
        snapshot = await self.runtime.read(prepare, body)
        if self._closed:
            raise ProactiveError("service_unavailable", "生产引擎已关闭。", 503)
        if key in self._manual_review_runs:
            raise ProactiveError("generation_running", "这一周期正在生成，请稍候。", 409)
        run_id = f"production-{uuid4().hex}"
        task = {
            "strategy": "ReviewStrategy", "application_type": "review",
            "trigger_reason": "manual_review",
            "trigger_content": {"type": "user_note", "content": snapshot["entries"]},
            "review_selection": {"review_type": kind, **body.model_dump()},
        }
        self._runs[run_id] = {
            "run_id": run_id, "request_id": run_id, "kind": "production",
            "status": "queued", "input": {"task": task, "attempts": 0},
            "result": None, "error": None,
        }
        self._manual_review_runs[key] = run_id
        self._queue.put_nowait([run_id])
        self._evict_runs()
        self.start()
        production_event("dispatch_committed", self._runs[run_id], run_ids=[run_id])
        return self.review_run(run_id)

    def review_run(self, run_id: str) -> dict:
        """Expose a small receipt without copying source records into polling responses."""
        self.runtime._check_loop()
        if run_id not in self._runs or "review_selection" not in self._runs[run_id]["input"]["task"]:
            raise ProactiveError("not_found", "当前进程中没有该回顾生成任务。", 404)
        run = self._runs[run_id]
        selection = run["input"]["task"]["review_selection"]
        start, end = period(selection["review_type"], selection["date"])
        ids = (run.get("result") or {}).get("reviewIds", [])
        return {
            "run_id": run_id, "review_type": selection["review_type"],
            "start_date": start, "end_date": end, "status": run["status"],
            "review_id": ids[0] if ids else None,
            "error": run.get("error"),
            "message": run.get("error_message") or (
                "服务已停止，请核对当前回顾后重试。" if run["status"] == "interrupted" else ""),
        }

    def latest_review_run(self, kind: str, day: str) -> dict | None:
        self.runtime._check_loop()
        start, _ = period(kind, day)
        for run_id, run in reversed(self._runs.items()):
            selection = run["input"]["task"].get("review_selection")
            if selection and selection["review_type"] == kind and period(kind, selection["date"])[0] == start:
                return self.review_run(run_id)
        return None

    async def generate_review(self, body: DailyReviewGenerate | ReviewGenerate) -> dict:
        """Keep the synchronous API while browser clients use submission receipts."""
        receipt = await self.submit_review(body)
        waiter = asyncio.get_running_loop().create_future()
        self._review_waiters[receipt["run_id"]] = waiter
        run, error = await asyncio.shield(waiter)
        if run["status"] != "succeeded":
            if isinstance(error, ProactiveError):
                raise error
            raise ProactiveError("review_generation_failed", "回顾生成失败，请查看当前内容后重试。", 502) from error
        ids = run["result"]["reviewIds"]
        if not ids:
            raise ProactiveError("review_generation_failed", "生成任务未保存回顾，请重试。", 502)
        return await self.runtime.read(self.reviews.detail, ids[0])

    def _active_tasks(self) -> Iterator[dict]:
        self.runtime._check_loop()
        return (run["input"]["task"] for run in self._runs.values()
                if run["status"] in {"queued", "running"})

    def generation_status(self) -> dict[str, dict[str, bool]]:
        """Read type-level activity from existing process-local run receipts."""
        active = {task["application_type"] for task in self._active_tasks()}
        return {kind: {"generating": kind in active} for kind in ("topic", "goal", "review")}

    async def retry(self, run_id: str) -> dict:
        self.runtime._check_loop()
        run = self.run(run_id)
        if self._closed or run["status"] not in {"failed", "interrupted"}:
            raise ProactiveError("invalid_run", "当前生产任务不能重试。", 409)
        selection = run["input"]["task"].get("review_selection")
        if selection:
            key = (selection["review_type"], period(selection["review_type"], selection["date"])[0])
            if key in self._manual_review_runs:
                raise ProactiveError("generation_running", "这一周期正在生成，请稍候。", 409)
            self._manual_review_runs[key] = run_id
        self._runs[run_id].update(status="queued", error=None, error_message=None)
        self._runs[run_id]["input"]["attempts"] = 0
        self._runs[run_id]["input"]["retry_requested"] = True
        if run["input"]["task"].get("target_topic"):
            self._runs.move_to_end(run_id)
        pending = [run_id]
        shared = self._memory_contexts.get(run_id)
        if shared and run["input"]["task"]["application_type"] == "goal":
            for other_id, other in self._runs.items():
                if (other.get("error") == "goal_generation_pending"
                        and self._memory_contexts.get(other_id) is shared):
                    other.update(status="queued", error=None, error_message=None)
                    other["input"]["attempts"] = 0
                    pending.append(other_id)
        self._queue.put_nowait(pending)
        self.start()
        return self.run(run_id)

    async def _update_claim(self, claims: dict[int, tuple[dict, int]], note: dict, *, retry: bool = False) -> None:
        entry_id = note["id"]

        async def update() -> bool:
            if entry_id in claims:
                lease = await self.runtime.call(renew_generation, self.storage, entry_id, claims[entry_id][1])
            else:
                lease = await self.runtime.call(claim_generation, self.storage, note, retry=retry)
            if lease is None:
                return False
            claims[entry_id] = (note, lease)
            return True

        operation = asyncio.create_task(update())
        try:
            acquired = await asyncio.shield(operation)
        except asyncio.CancelledError:
            # The underlying database call may already have committed.
            await asyncio.gather(operation, return_exceptions=True)
            raise
        if not acquired:
            raise ProactiveError("production_claimed", "这条记录已被领取或生成完毕。", 409)

    async def _consume(self) -> None:
        while True:
            ids = await self._queue.get()
            first = self._runs[ids[0]]
            task = first["input"]["task"]
            claims: dict[int, tuple[dict, int]] = {}
            shared = self._memory_contexts.get(ids[0])
            completed = failed = False
            try:
                if task["trigger_reason"] == "record_persisted":
                    retry = first["input"].pop("retry_requested", False)
                    for note in task["trigger_content"]["content"]:
                        await self._update_claim(claims, note, retry=retry)
                for run_id in ids:
                    run = self._runs[run_id]
                    context = ProductionExecution(run)
                    failure = None
                    with log_scope(request_id=run_id, agent_run_id=run_id, agent="ApplicationDataUpdate"):
                        for attempt in range(3):
                            run["status"] = "running"
                            run["input"]["attempts"] = attempt + 1
                            started = perf_counter()
                            try:
                                for note, _ in claims.values():
                                    await self._update_claim(claims, note)
                                result = await self.execute(context)
                                if run["input"]["task"].get("review_selection") and not result.get("reviewIds"):
                                    raise ProactiveError("review_generation_failed", "生成任务未保存回顾，请重试。", 502)
                            except asyncio.CancelledError:
                                run.update(status="interrupted", error="service_stopped")
                                production_event("run_stopped", run, status="interrupted")
                                raise
                            except Exception as exc:
                                failure = exc
                                code = exc.code if isinstance(exc, ProactiveError) else "production_failed"
                                run.update(status="failed", error=code, error_message=(
                                    str(exc) if isinstance(exc, ProactiveError)
                                    else "生成失败，请核对当前内容后重试。"))
                                retryable = (not isinstance(exc, ProactiveError) or exc.status >= 500) and not (
                                    context.log_details.get("committed_database_updates", False))
                                production_event("run_failed", run, level=logging.ERROR,
                                                 error_code=code, error_type=type(exc).__name__,
                                                 phase=context.log_details.get("phase"),
                                                 file_changes=context.log_details.get("application_file_changes", []),
                                                 retry_eligible=retryable and attempt < 2,
                                                 retry_exhausted=retryable and attempt == 2)
                                if not retryable or attempt == 2:
                                    break
                                production_event("retry_queued", run, next_attempt=attempt + 2)
                            else:
                                run.update(status="succeeded", result=result, error=None, error_message=None)
                                production_event("strategy_committed", run,
                                                 duration_seconds=round(perf_counter() - started, 3),
                                                 **production_result(result, context.log_details.get("application_file_changes")),
                                                 **{k: v for k, v in context.log_details.items()
                                                    if k != "application_file_changes"})
                                break
                    waiter = self._review_waiters.pop(run_id, None)
                    selection = run["input"]["task"].get("review_selection")
                    if selection:
                        self._manual_review_runs.pop(
                            (selection["review_type"], period(selection["review_type"], selection["date"])[0]), None)
                    if waiter is not None:
                        if not waiter.done():
                            waiter.set_result((deepcopy(run), failure))
                if claims and shared:
                    completed = all(run["status"] == "succeeded" for run in shared.runs)
                    failed = not completed
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                code = exc.code if isinstance(exc, ProactiveError) else "production_failed"
                if code not in {"stale_source", "production_claimed"}:
                    logger.exception("Could not start journal production")
                for run_id in ids:
                    run = self._runs[run_id]
                    if run["status"] in {"queued", "running"}:
                        run.update(status="failed", error=code)
                        production_event("run_failed", run, error_code=code)
            finally:
                try:
                    for note, lease in claims.values():
                        try:
                            await self.runtime.call(finish_generation, self.storage, note, lease,
                                                    completed=completed, failed=failed, internal=True)
                        except Exception:
                            logger.exception("Could not persist application generation result entry_id=%s", note["id"])
                finally:
                    self._queue.task_done()

    def snapshot(self, search: str = "", offset: int = 0, entry_id: int | None = None) -> dict:
        return production_snapshot(self.storage, self.goals, search=search, offset=offset, entry_id=entry_id)

    def _linked_topic(self, entry_id: int) -> dict | None:
        with self.storage.transaction(write=False) as db:
            row = db.one("""SELECT t.id,t.name FROM topics t
                JOIN application_entry_relations r ON r.application_id=t.id
                WHERE r.application_type='topic' AND r.entry_id=?""", (entry_id,))
            return dict(row) if row else None

    async def execute(self, context: ProductionExecution) -> dict:
        task = context.run["input"]["task"]
        context.log_details["phase"] = "prepare"
        production_event("strategy_started", context.run)
        strategy = self.strategies.get(task["strategy"])
        if strategy is None:
            raise ProactiveError("unknown_strategy", "Production strategy is not registered.")
        if strategy.application_type == "topic" and task["trigger_reason"] == "record_persisted":
            shared = self._memory_contexts[context.run["run_id"]]
            if any(run["status"] != "succeeded" for run in shared.goal_runs):
                raise ProactiveError("goal_generation_pending", "请先重试本次随记的目标生成。", 409)
            notes = task["trigger_content"]["content"]
            source_todos = await self.runtime.read(
                todo_sources, self.storage, [note["id"] for note in notes])
            actionable_ids = {row["entry_id"] for row in source_todos}
            if actionable_ids:
                eligible = [note for note in notes
                            if note["id"] not in actionable_ids or is_long_topic_note(note["content"])]
                previous_content = task["trigger_content"].get("previous_content")
                if not eligible and previous_content is not None and previous_content != notes[0]["content"]:
                    target = await self.runtime.read(self._linked_topic, notes[0]["id"])
                    if target:
                        task = {**task, "target_topic": target,
                                "instructions": task["instructions"] + "\n\n" + linked_topic_edit_task()}
                        eligible = notes
                notes = eligible
                if not notes:
                    production_event("agent_skipped", context.run, reason="records_have_todos")
                    return {}
                retained_ids = {note["id"] for note in notes}
                task = {**task, "trigger_content": {**task["trigger_content"], "content": notes}}
                retained_todos = [row for row in source_todos if row["entry_id"] in retained_ids]
                if retained_todos:
                    task["source_todos"] = retained_todos
        await self._prepare_memory(context, task)
        if strategy.application_type == "review":
            return await self.execute_reviews(context, task)
        snapshot = await self.runtime.read(self.snapshot)
        if task.get("target_topic"):
            current = await self.runtime.read(TopicService(self.storage).content, task["target_topic"]["id"])
            snapshot["entries"] = current["topic"]["entries"]
            snapshot["topics"] = [current["topic"]]
        entries_by_id = {entry["id"]: entry for entry in snapshot["entries"]}
        for note in task["trigger_content"]["content"]:
            entry = entries_by_id.get(note["id"])
            if entry is None:
                page = await self.runtime.read(self.snapshot, entry_id=note["id"])
                if not page["entries"]:
                    raise ProactiveError("stale_source", "触发记录已删除或不可用。", 409)
                entry = page["entries"][0]
                snapshot["entries"].append(entry)
            if entry["content"] != note["content"]:
                raise ProactiveError("stale_source", "触发记录已更新。", 409)
        return await self._execute_agent(context, task, snapshot)

    async def _prepare_memory(self, context: ProductionExecution, task: dict) -> None:
        """Prepare once before business generation; retries and sibling strategies reuse it."""
        from siada.config.conf_store import get_conf_section
        from siada.services.proactive.production_references import production_references

        shared = self._memory_contexts.setdefault(context.run["run_id"], ProductionMemoryContext())
        async with shared.lock:
            if shared.reference is not None:
                production_event("memory_context_reused", context.run,
                                 search_status=shared.reference["search_status"])
                return
            context.log_details["phase"] = "memory"
            reference = {}
            production_event("memory_preparation_started", context.run)
            started = perf_counter()
            memory_task = {
                "work_dir": str(self.storage.root),
                "trigger_reason": task["trigger_reason"],
                "trigger_content": deepcopy({key: value for key, value in task["trigger_content"].items()
                                              if key != "previous_content"}),
            }
            if task.get("target_topic"):
                memory_task["target_topic"] = deepcopy(task["target_topic"])
            try:
                async with asyncio.timeout(MEMORY_SEARCH_TIMEOUT_SECONDS):
                    reference = await production_references(self.profile_reader, reference=reference)
                    if get_conf_section("memory").get("enabled", True) is False:
                        reference["search_status"] = "disabled"
                        shared.reference = reference
                        production_event("memory_preparation_skipped", context.run, reason="memory_disabled")
                        return
                    summary = await self.memory_agent(memory_task, deepcopy(reference))
                if not isinstance(summary, str) or not summary.strip():
                    raise ValueError("Memory retrieval returned an empty summary.")
                reference.update(summary=summary.strip(), search_status="succeeded")
            except asyncio.CancelledError:
                # Cancellation leaves preparation uncommitted for explicit retry.
                production_event("memory_preparation_cancelled", context.run)
                raise
            except Exception as exc:
                reference["search_status"] = "failed"
                production_event("memory_preparation_failed", context.run, level=logging.WARNING,
                                 error_type=type(exc).__name__,
                                 duration_seconds=round(perf_counter() - started, 3))
            shared.reference = reference
            production_event("memory_preparation_completed", context.run,
                             search_status=reference["search_status"],
                             summary_characters=len(reference.get("summary", "")),
                             duration_seconds=round(perf_counter() - started, 3))

    def _sync_topic_content_updates(self, file_changes: list[dict]) -> set[int]:
        """Advance topic activity and return topics with verified native edits."""
        changed_paths = {
            (change["application_id"], change["path"])
            for change in file_changes
            if change["application_type"] == "topic" and change["field"] == "content_path"
            and change["change"] in {"created", "updated"}
        }
        if not changed_paths:
            return set()
        updated = set()
        with self.storage.transaction() as db:
            for topic_id, path in sorted(changed_paths):
                topic = self.storage._get(db, "topics", topic_id)
                if topic["content_path"] == path:
                    self.storage._touch(db, "topics", topic_id)
                    updated.add(topic_id)
        return updated

    async def _complete_record_source(
        self, context: ProductionExecution, database: ApplicationDatabase, file_topic_ids: set[int],
    ) -> None:
        notes = context.run["input"]["task"]["trigger_content"]["content"]
        if len(notes) != 1:
            return
        entry_id = notes[0]["id"]
        if database.task["application_type"] == "topic":
            kind = "topic"
            target_ids = file_topic_ids | database.changed_topic_ids
            if len(target_ids) > 1 and not await self.runtime.read(self._linked_topic, entry_id):
                production_event("topic_source_ambiguous", context.run, level=logging.WARNING,
                                 topic_ids=sorted(target_ids))
        else:
            kind = "todo"
            target_ids = set(database.result["progressIds"])
        if len(target_ids) == 1:
            if file_topic_ids:
                # A retry cannot rediscover a native edit already on disk.
                context.log_details["committed_database_updates"] = True
            relation_id = await self.runtime.call(database.backfill_source, entry_id, kind, next(iter(target_ids)))
            if relation_id is not None:
                database.result["relationIds"].append(relation_id)

    async def _execute_agent(self, context: ProductionExecution, task: dict, snapshot: dict) -> dict:
        database = ApplicationDatabase(self.runtime, task, snapshot)
        storage = await self.runtime.read(database.description)
        task = {**task, "work_dir": str(self.storage.root), "storage": storage,
                "reference": deepcopy(self._memory_contexts[context.run["run_id"]].reference)}
        if task.get("review_type") == "daily":
            from siada.services.proactive.review_budget import prepare_daily_context
            task = await asyncio.to_thread(prepare_daily_context, task, snapshot["current"])
        production_event("input_prepared", context.run, input_entry_count=len(snapshot.get("entries", [])))
        context.log_details["phase"] = "file_snapshot"
        admission = asyncio.create_task(self.runtime.call(self.storage.begin_production))
        before_files = None
        try:
            await asyncio.shield(admission)
            before_files = await self.runtime.read(application_file_snapshot, self.storage, task["application_type"])
            context.log_details["phase"] = "agent"
            context.log_details["agent_calls"] = context.log_details.get("agent_calls", 0) + 1
            production_event("agent_started", context.run)
            await self.agent(task, snapshot, database)
            after_files = await self.runtime.read(application_file_snapshot, self.storage, task["application_type"])
            context.log_details["application_file_changes"] = application_file_changes(before_files, after_files)
            production_event("agent_returned", context.run)
            context.log_details["phase"] = "validation"
            await self.runtime.read(self.storage.verify_files)
            file_topic_ids = await self.runtime.call(
                self._sync_topic_content_updates, context.log_details["application_file_changes"])
            if task["trigger_reason"] == "record_persisted" and task["application_type"] in {"topic", "goal"}:
                await self._complete_record_source(context, database, file_topic_ids)
                if task["application_type"] == "goal":
                    await self.runtime.read(database.validate_goal_sources)
            production_event("updates_verified", context.run, **production_result(
                database.result, context.log_details["application_file_changes"]))
            if task.get("trigger_reason") == "topic_supplement":
                await self.runtime.call(
                    self.storage.queue_page_supplement, task["target_topic"]["id"],
                    context.run["run_id"], task["trigger_content"]["feedback"])
            return database.result
        except BaseException:
            if before_files is not None:
                try:
                    after_files = await self.runtime.read(application_file_snapshot, self.storage, task["application_type"])
                    context.log_details["application_file_changes"] = application_file_changes(before_files, after_files)
                except Exception:
                    logger.exception("Could not inspect application file changes after production failure")
            if any(database.result.values()):
                context.run["result"] = database.result
            required_tags = await self.runtime.read(
                database.tags.missing_ids, task["application_type"], internal=True)
            if required_tags:
                context.run["input"]["task"]["tagging_application_ids"] = sorted(required_tags)
            raise
        finally:
            context.log_details["committed_database_updates"] = (
                context.log_details.get("committed_database_updates", False) or any(database.result.values()))
            try:
                await admission
            except Exception:
                pass
            else:
                await self.runtime.call(self.storage.end_production, internal=True)

    async def execute_reviews(self, context: ProductionExecution, task: dict) -> dict:
        selection = task.get("review_selection")
        if not selection:
            raise ProactiveError("invalid_trigger", "请手动选择回顾周期并提交生成。")
        body = (DailyReviewGenerate(date=selection["date"]) if selection["review_type"] == "daily"
                else ReviewGenerate.model_validate(selection))
        prepare = self.reviews.prepare_daily if isinstance(body, DailyReviewGenerate) else self.reviews.prepare_summary
        snapshots = [await self.runtime.read(prepare, body)]
        context.log_details.update(agent_calls=0, review_periods=[])
        production_event("reviews_prepared", context.run, period_count=len(snapshots),
                         outcome="ready" if snapshots else "no_changed_periods")
        result = {"reviewIds": [], "periods": len(snapshots)}
        for snapshot in snapshots:
            details = {key: snapshot[key] for key in ("review_type", "start_date", "end_date")}
            allowed_ids = sorted(e["id"] for e in snapshot["entries"])
            period_task = {
                **task, **details, "allowed_entry_ids": allowed_ids,
                "completed_actions": snapshot["statistics"]["actions"],
                "instructions": (
                    review_task(snapshot["start_date"], snapshot["current"]) if snapshot["review_type"] == "daily"
                    else (weekly_review_task if snapshot["review_type"] == "weekly" else monthly_review_task)(
                        snapshot["start_date"], snapshot["end_date"], snapshot["current"])),
                "trigger_content": {
                    **task["trigger_content"],
                    "content": snapshot["entries"],
                },
            }
            if "source_reviews" in snapshot:
                period_task["selected_reviews"] = snapshot["source_reviews"]
                period_task["source_review_ids"] = [review["id"] for review in snapshot["source_reviews"]]
            details.update(entry_ids=[e["id"] for e in snapshot["entries"]],
                           completed_action_count=len(snapshot["statistics"]["actions"]), agent_calls=0)
            production_event("review_period_prepared", context.run, **details)
            if snapshot.get("cli_activity"):
                period_task["cli_activity"] = snapshot["cli_activity"]
            if snapshot["entries"] or snapshot.get("cli_activity") or snapshot.get("source_reviews"):
                saved = await self._execute_agent(context, period_task, snapshot)
                result["reviewIds"].extend(i for i in saved["reviewIds"] if i not in result["reviewIds"])
                details["agent_calls"] = 1
            else:
                # Manual generation rejects periods without source entries during preparation.
                # Automatic daily reviews may encounter completed actions in a period with zero
                # eligible notes. Before restoring that path, adapt the legacy _write call to
                # supply Markdown content and source entry IDs.
                production_event("agent_skipped", context.run, **details, reason="no_period_entries")

                def save_actions():
                    with self.storage.transaction() as db:
                        return self.reviews._write(db, snapshot, [])

                saved = await self.runtime.call(save_actions)
                if saved:
                    result["reviewIds"].append(saved["id"])
                    context.log_details["committed_database_updates"] = True
            context.log_details["review_periods"].append(details)
        return result