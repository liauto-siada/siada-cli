"""Loop-owned run queues and asynchronous access to the shared business store."""

import asyncio
import logging
from time import perf_counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Awaitable, Callable

from siada.services.proactive.models import ProactiveError, TERMINAL_STATUSES
from siada.services.proactive.storage import ProactiveStorage
from siada.foundation.log_context import log_scope
from siada.services.proactive.production_logging import production_event

logger = logging.getLogger("siada.daemon.proactive.runs")


class EventSubscription:
    def __init__(self, queue: asyncio.Queue) -> None:
        self.queue = queue


class RunEvents:
    """Bounded transient events; slow subscribers reconnect to a durable snapshot."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[EventSubscription]] = {}

    def subscribe(self, scope: str) -> EventSubscription:
        subscription = EventSubscription(asyncio.Queue(maxsize=128))
        self._subscribers.setdefault(scope, set()).add(subscription)
        return subscription

    def unsubscribe(self, scope: str, subscription: EventSubscription) -> None:
        subscribers = self._subscribers.get(scope, set())
        subscribers.discard(subscription)
        if not subscribers:
            self._subscribers.pop(scope, None)

    def publish(self, scope: str, event: dict) -> None:
        for subscription in tuple(self._subscribers.get(scope, ())):
            if subscription.queue.full():
                while not subscription.queue.empty():
                    subscription.queue.get_nowait()
                subscription.queue.put_nowait({"type": "subscription.reset"})
                self.unsubscribe(scope, subscription)
            else:
                subscription.queue.put_nowait(event)

    def close(self) -> None:
        for scope in tuple(self._subscribers):
            self.publish(scope, {"type": "subscription.closed"})
        self._subscribers.clear()


@dataclass
class RunOutput:
    result: dict
    # A synchronous transaction callback; it must not call models or generate files.
    publish: Callable | None = None


class RunContext:
    def __init__(self, runtime: "ProactiveRunRuntime", run: dict) -> None:
        self.runtime = runtime
        self.run = run
        self.log_details = {"phase": "claim"}

    async def wait_for_input(self, interaction: dict) -> str:
        run_id = self.run["run_id"]
        event = asyncio.Event()
        self.runtime._responses[run_id] = event
        try:
            saved = await self.runtime.call(
                self.runtime.storage.require_input, run_id, self.run["input_sequence"], interaction,
            )
            self.runtime.notify(saved, "run.input_required")
            await event.wait()
            self.run = await self.runtime.read(self.runtime.storage.run, run_id)
            if self.run["status"] != "running":
                raise asyncio.CancelledError()
            return self.run["input"]["responses"][-1]["answer"]
        finally:
            self.runtime._responses.pop(run_id, None)

    def emit(self, event_type: str, payload: dict) -> None:
        """Only transient output; durable state is published after the storage commit."""
        self.runtime.events.publish(self.run["scope"], {
            "type": event_type, "runId": self.run["run_id"], "payload": payload,
        })


Handler = Callable[[RunContext], Awaitable[RunOutput | None]]


class ProactiveRunRuntime:
    """One owner loop; handlers run serially per scope independently of HTTP/SSE."""

    def __init__(self, storage: ProactiveStorage) -> None:
        self.storage = storage
        self.events = RunEvents()
        self.handlers: dict[str, Handler] = {}
        self._executor: ThreadPoolExecutor | None = None
        self._read_executor: ThreadPoolExecutor | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._io: set[asyncio.Future] = set()
        self._active: dict[str, asyncio.Task] = {}
        self._active_inputs: dict[str, int] = {}
        self._scopes: set[str] = set()
        self._responses: dict[str, asyncio.Event] = {}
        self._dispatcher: asyncio.Task | None = None
        self._wakeup: asyncio.Event | None = None
        self._accepting = False
        self._closing = False

    def register(self, kind: str, handler: Handler) -> None:
        from siada.services.proactive.models import identity
        identity(kind)
        if kind in self.handlers:
            raise ValueError(f"Run handler already registered: {kind}")
        self.handlers[kind] = handler

    def _check_loop(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("V3 runtime belongs to a different event loop")

    async def initialize(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="siada-proactive-storage")
        self._read_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="siada-proactive-read")
        self._wakeup = asyncio.Event()
        self._closing = False
        await self.call(self.storage.initialize, internal=True)
        await self.call(self.storage.recover_runs, internal=True)
        # Admission starts only after the HTTP listener is ready.

    def start(self) -> None:
        self._check_loop()
        self._accepting = True
        self._dispatcher = asyncio.create_task(self._dispatch(), name="proactive-run-dispatcher")
        self._wakeup.set()

    async def call(self, function: Callable, *args, internal: bool = False, **kwargs):
        return await self._call(self._executor, function, args, kwargs, internal=internal, readonly=False)

    async def read(self, function: Callable, *args, internal: bool = False, **kwargs):
        """Run an independent read without joining the write queue."""
        return await self._call(self._read_executor, function, args, kwargs, internal=internal, readonly=True)

    async def _call(
        self, executor: ThreadPoolExecutor | None, function: Callable, args: tuple, kwargs: dict,
        *, internal: bool, readonly: bool,
    ):
        self._check_loop()
        if executor is None or (not internal and not self._accepting):
            raise ProactiveError("service_unavailable", "V3 business service is not accepting commands.", 503)

        def invoke():
            if readonly:
                with self.storage.read_only():
                    return function(*args, **kwargs)
            return function(*args, **kwargs)

        future = self._loop.run_in_executor(executor, invoke)
        self._io.add(future)
        def finished(item: asyncio.Future) -> None:
            self._io.discard(item)
            if not item.cancelled():
                # Retrieve failures even if the HTTP caller disconnected.
                item.exception()
        future.add_done_callback(finished)
        # A disconnected/cancelled caller cannot interrupt an admitted transaction.
        return await asyncio.shield(future)

    async def submit(self, *args, **kwargs) -> dict:
        result = await self.call(self.storage.submit, *args, **kwargs)
        self._wakeup.set()
        return result

    def notify(self, run: dict, event_type: str = "run.updated") -> None:
        event = {"type": event_type, "runId": run["run_id"], "requestId": run["request_id"], "run": run}
        self.events.publish(run["scope"], event)
        # Recording subscriptions use their individual run identity.
        if run["scope"] != run["run_id"]:
            self.events.publish(run["run_id"], event)

    async def _dispatch(self) -> None:
        while not self._closing:
            self._wakeup.clear()
            runs = await self.read(self.storage.queued_runs)
            for run in runs:
                if run["kind"] not in self.handlers or run["scope"] in self._scopes:
                    continue
                self._scopes.add(run["scope"])
                task = asyncio.create_task(self._execute(run), name=f"proactive-run-{run['run_id']}")
                self._active[run["run_id"]] = task
                self._active_inputs[run["run_id"]] = run["input_sequence"]
            try:
                # Also discovers transactions committed before a caller disconnected.
                await asyncio.wait_for(self._wakeup.wait(), timeout=0.25)
            except TimeoutError:
                pass

    async def _execute(self, queued: dict) -> None:
        if queued["kind"] != "recording":
            await self._execute_scoped(queued)
            return
        with log_scope(request_id=queued["request_id"], agent_run_id=queued["run_id"],
                       agent="Journal"):
            await self._execute_scoped(queued)

    async def _execute_scoped(self, queued: dict) -> None:
        run_id = queued["run_id"]
        context = None
        started = perf_counter()
        observed = queued["kind"] == "recording"
        try:
            run = await self.call(self.storage.claim_run, run_id)
            if run is None:
                return
            context = RunContext(self, run)
            if observed:
                production_event("run_started", run, kind=run["kind"])
            self.notify(run)
            output = await self.handlers[run["kind"]](context)
            if output is None:
                saved = await self.read(self.storage.run, run_id)
                if saved["status"] != "input_required" and saved["input_sequence"] <= context.run["input_sequence"]:
                    raise TypeError("A suspended handler must persist a pending interaction")
                self.notify(saved)
                if observed:
                    production_event("run_suspended", saved, status=saved["status"],
                                     duration_seconds=round(perf_counter() - started, 3))
                return
            if not isinstance(output, RunOutput):
                raise TypeError("Run handler must return RunOutput")
            context.log_details["phase"] = "commit"
            saved = await self.call(
                self.storage.complete_run, run_id, context.run["input_sequence"], output.result, output.publish,
                internal=True,
            )
            self.notify(saved)
            if observed:
                elapsed = round(perf_counter() - started, 3)
                production_event("run_completed", saved, duration_seconds=elapsed)
        except asyncio.CancelledError:
            run = await self.read(self.storage.run, run_id, internal=True)
            if context is not None and run["input_sequence"] != context.run["input_sequence"]:
                # A newer admitted input owns this run; cancelling stale work
                # must not cancel the replacement queued phase.
                self.notify(run)
                if observed:
                    production_event("run_superseded", run, duration_seconds=round(perf_counter() - started, 3))
                raise
            if run["status"] not in TERMINAL_STATUSES:
                status = "cancelled" if run["status"] in {"cancel_requested", "queued"} else "interrupted"
                saved = await self.call(
                    self.storage.set_run_state, run_id, status,
                    error="service_stopped" if self._closing else None, internal=True,
                )
                self.notify(saved)
            if observed:
                production_event("run_stopped", saved if run["status"] not in TERMINAL_STATUSES else run,
                                 phase=context.log_details["phase"] if context else "claim",
                                 duration_seconds=round(perf_counter() - started, 3))
            raise
        except Exception as exc:
            logger.exception("Background run failed request=%s run=%s scope=%s", queued["request_id"], run_id, queued["scope"])
            run = await self.read(self.storage.run, run_id, internal=True)
            if run["status"] == "running":
                saved = await self.call(self.storage.set_run_state, run_id, "failed",
                                        error=exc.code if isinstance(exc, ProactiveError) else "run_failed",
                                        internal=True)
                self.notify(saved)
            if observed:
                current = saved if run["status"] == "running" else run
                attempts = current["input"].get("attempts", 0)
                production_event("run_failed", current, level=logging.ERROR,
                                 phase=context.log_details["phase"] if context else "claim",
                                 error_type=type(exc).__name__, error_code=current.get("error"),
                                 retry_eligible=current["kind"] == "production" and attempts < 3,
                                 retry_exhausted=current["kind"] == "production" and attempts >= 3,
                                 duration_seconds=round(perf_counter() - started, 3))
        finally:
            self._active.pop(run_id, None)
            self._active_inputs.pop(run_id, None)
            self._scopes.discard(queued["scope"])
            if self._wakeup:
                self._wakeup.set()

    def cancel_stale_input(self, run_id: str, sequence: int) -> None:
        """Stop a recording phase superseded by a newer durable input."""
        self._check_loop()
        if self._active_inputs.get(run_id, sequence) < sequence:
            self._active[run_id].cancel()

    async def cancel(self, run_id: str) -> dict:
        run = await self.read(self.storage.run, run_id)
        if run["status"] in TERMINAL_STATUSES:
            return run
        status = "cancelled" if run["status"] == "queued" else "cancel_requested"
        saved = await self.call(self.storage.set_run_state, run_id, status)
        task = self._active.get(run_id)
        if task is not None:
            task.cancel()
        elif saved["status"] == "cancel_requested":
            saved = await self.call(self.storage.set_run_state, run_id, "cancelled")
        self.notify(saved)
        if saved["kind"] == "recording":
            production_event("cancel_requested", saved, status=saved["status"])
        return saved

    async def respond(self, request_id: str, run_id: str, interaction_id: str, sequence: int, answer: str) -> dict:
        if run_id not in self._responses:
            # A lost HTTP response can be retried after the handler has advanced.
            try:
                await self.read(self.storage.request, request_id)
            except ProactiveError as exc:
                if exc.status != 404:
                    raise
                raise ProactiveError("run_interrupted", "This run has no live interaction; query its saved state.", 409) from exc
            return await self.call(self.storage.respond, request_id, run_id, interaction_id, sequence, answer)
        result = await self.call(self.storage.respond, request_id, run_id, interaction_id, sequence, answer)
        self._responses[run_id].set()
        self.notify(await self.read(self.storage.run, run_id))
        return result

    async def close(self) -> None:
        self._check_loop()
        self._accepting = False
        self._closing = True
        try:
            if self._dispatcher is not None:
                self._dispatcher.cancel()
                await asyncio.gather(self._dispatcher, return_exceptions=True)
                self._dispatcher = None
            tasks = tuple(self._active.values())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._active.clear()
            self._scopes.clear()
            self._responses.clear()
            # Drain admitted database work before releasing its worker or provider owner.
            while self._io:
                pending = tuple(self._io)
                await asyncio.gather(*pending, return_exceptions=True)
                # An already completed batch can return without yielding to its done callbacks.
                self._io.difference_update(pending)
        finally:
            self.events.close()
            if self._read_executor is not None:
                self._read_executor.shutdown(wait=False, cancel_futures=True)
                self._read_executor = None
            if self._executor is not None:
                # If the owner's deadline cancels cleanup, keep admitted writes
                # running but ensure the worker exits when they finish. The web
                # owner reports unavailable rather than claiming a clean stop.
                self._executor.shutdown(wait=False)
                self._executor = None