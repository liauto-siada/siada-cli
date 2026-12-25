"""Per-run SDK bridge for authoritative FileSession effective context.

Keep the same admission ID when retrying an interrupted logical run.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import uuid
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Iterator

from agents import Agent, Model, RunConfig
from agents.memory.session import SessionABC
from agents.models.fake_id import FAKE_RESPONSES_ID

from siada.foundation.logging import logger
from siada.provider.token_counting import TokenCountingInfo, provider_token_counting_info, token_counting_info_from_model
from siada.services.compaction_event import CompactionEvent, wait_for_compaction_write
from siada.services.file_session import FileSession
from siada.services.model_wrapper import ModelProviderWrapper, ModelWrapper
from siada.services.response_throughput import ResponseTimingSample
from siada.services.session_storage import ContextVersionConflict, SessionStorageError

if TYPE_CHECKING:
    from siada.agent_hub.context_filter.basic_compaction import BasicCompactionStats
    from siada.agent_hub.context_filter.request_token_estimator import RequestTokenBaseline


_REMINDER_QUEUES = (
    "pending_reminder_items", "pending_hallucination_reminder_items",
    "pending_repeated_tool_reminder_items",
)


def _native_item(item: dict) -> dict:
    """Ignore SDK display-only metadata for admission identity checks."""
    result = copy.deepcopy(item)
    result.pop("_agents_tool_description", None)
    result.pop("_agents_tool_title", None)
    return result


@dataclass
class _EffectiveRunCapture:
    storage: FileSession
    bridge: EffectiveContextSession | None = None


_effective_run_capture: ContextVar[_EffectiveRunCapture | None] = ContextVar(
    "effective_run_capture", default=None,
)


@contextmanager
def capture_effective_run(storage: FileSession) -> Iterator[_EffectiveRunCapture]:
    """Expose the root attempt's bridge to the caller that owns stream recovery."""
    capture = _EffectiveRunCapture(storage)
    token = _effective_run_capture.set(capture)
    try:
        yield capture
    finally:
        _effective_run_capture.reset(token)


async def configure_effective_run(storage, config: RunConfig, *, agent: Agent):
    """Install the default bridge, rebuilding legacy history when needed."""
    if not isinstance(storage, FileSession):
        logger.info(
            "[effective-context][run] session=%s mode=passthrough bridge=disabled storage=%s",
            getattr(storage, "session_id", None), type(storage).__name__,
        )
        return storage, config
    if not storage.has_prepared_context:
        await storage.migrate_legacy_context(allow_history_only=True)
    bridge = EffectiveContextSession(storage)
    capture = _effective_run_capture.get()
    if capture is not None and capture.storage is storage and capture.bridge is None:
        capture.bridge = bridge
    return bridge, bridge.configure_run(config, agent=agent)


class EffectiveContextSession(SessionABC):
    """Own one SDK run's admission scope without modifying provider payloads."""

    session_settings: Any = None

    def __init__(self, storage: FileSession, *, admission_id: str | None = None):
        self.storage = storage
        self.session_id = storage.session_id
        self.admission_id = admission_id if admission_id is not None else uuid.uuid4().hex
        if not isinstance(self.admission_id, str) or not self.admission_id:
            raise ValueError("Admission ID must be a nonempty string")
        self._input: list[dict] | None = None
        self._input_message_ids: list[str] = []
        self._input_save_pending = False
        self._batch_index = 0
        self._request_input: list[dict] | None = None
        self._request_version: int | None = None
        self._request_context: Any = None
        self._request_token_signature: str | None = None
        self._request_signature_components: dict[str, str] = {}
        self._request_agent: Any = None
        self._request_instructions: str | None = None
        # Only this bridge's serial request admission owns these diagnostics.
        # Retain counts and a digest, not a second input copy or model state;
        # reset before each filter and consume on response, including retries.
        self._request_budget: tuple[int, str, str, str] | None = None
        self.token_counting_info: TokenCountingInfo | None = None
        self.token_budget_model_settings: Any = None
        self._pending_contexts: list[str] = []
        self._pending_finalization: tuple[list[dict], list[str]] | None = None
        self._request_commit_done: asyncio.Event | None = None
        self._pending_checkpoints: list[str] = []
        self._restore_generation: int | None = None
        self._response_index = 0
        self._pending_response: tuple[Any, RequestTokenBaseline | None, list[dict]] | None = None
        self._ui_history_write: asyncio.Future[None] | None = None
        self._response_timing: tuple[str | None, ResponseTimingSample] | None = None
        self._throughput_run: Any = None

    def observe_response_timing(self, response_id: str | None, tokens: int | None,
                                request_seconds: float | None, ttft_seconds: float | None = None,
                                generation_seconds: float | None = None) -> None:
        """Stage model request timing only; response persistence owns sample admission.

        ``ttft_seconds`` is the first user-visible output. ``generation_seconds``
        is the first output-bearing event (including a reasoning item start) and
        starts the decode interval, so the two can differ for reasoning models.
        """
        self._response_timing = None
        run = self._throughput_run
        if run is not None and run.is_current():
            sample = ResponseTimingSample.from_observation(
                tokens, request_seconds, ttft_seconds, generation_seconds,
            )
            if sample is not None:
                self._response_timing = (response_id, sample)

    @property
    def request_identity(self) -> str:
        return f"{self.admission_id}:request:{self._response_index}"

    def token_baseline_from_response(self, response: Any) -> RequestTokenBaseline | None:
        """Stage server total usage; this is not yet a durable response anchor."""
        from siada.agent_hub.context_filter.request_token_estimator import RequestTokenBaseline

        if self._request_token_signature is None or self._request_input is None:
            return None
        return RequestTokenBaseline.from_response(
            self._request_token_signature, self._request_input, getattr(response, "usage", None),
            restore_generation=self._restore_generation or 0,
            session_id=self.session_id,
            signature_components=self._request_signature_components,
        )

    @staticmethod
    def _budget_input_signature(items: list[dict], instructions: str | None) -> str:
        from siada.agent_hub.context_filter.utils import compute_message_signature

        return compute_message_signature({
            "items": [{key: value for key, value in item.items()
                       if key not in {"_agents_tool_description", "_agents_tool_title"}} for item in items],
            "instructions": instructions or "",
        })

    def record_request_budget(
        self, tokens: int, token_mode: str, protocol: str, items: list[dict], instructions: str | None,
    ) -> None:
        """Record the filter's budget, without recounting after hooks/compaction."""
        self._request_budget = (tokens, token_mode, protocol, self._budget_input_signature(items, instructions))

    def _log_response_budget(self, response: Any) -> None:
        from siada.agent_hub.context_filter.request_token_estimator import RequestTokenBaseline

        usage = getattr(response, "usage", None)
        # Reuse usage validation even when input overrides prohibit an anchor.
        counted = RequestTokenBaseline.from_response("diagnostic", [], usage, session_id=self.session_id)

        def safe_count(value: Any) -> int | str:
            return value if type(value) is int and value >= 0 else "unavailable"

        budget = self._request_budget
        self._request_budget = None
        input_matches = budget is not None and self._request_input is not None and budget[3] == self._budget_input_signature(
            self._request_input, self._request_instructions,
        )
        difference: int | str = "unavailable"
        comparison = "unavailable"
        if budget is None:
            reason = "budget_not_counted"
        elif counted is None:
            reason = "invalid_server_usage"
        elif not input_matches:
            reason = "admitted_input_changed"
        else:
            difference = budget[0] - counted.input_tokens
            comparison = "matched" if difference == 0 else "underestimate" if difference < 0 else "overestimate"
            reason = "cache_inclusive_server_usage"
        logger.info(
            "[CTX-BUILD][response] session=%s request=%s request_budget_tokens=%s server_input_tokens=%s "
            "reported_input_tokens=%s cached_tokens=%s protocol=%s token_mode=%s "
            "budget_scope=filter_input input_matches=%s comparison=%s reason=%s budget_minus_server_tokens=%s",
            self.session_id, self.request_identity, budget[0] if budget is not None else "unavailable",
            counted.input_tokens if counted is not None else "unavailable",
            safe_count(getattr(usage, "input_tokens", None)),
            safe_count(getattr(getattr(usage, "input_tokens_details", None), "cached_tokens", None)),
            budget[2] if budget is not None else getattr(self.token_counting_info, "protocol", "unavailable"),
            budget[1] if budget is not None else "unavailable", input_matches, comparison, reason, difference,
        )

    async def response_received(self, response: Any) -> None:
        """Schedule visible messages for persistence alongside tool execution."""
        await self.flush_ui_history()
        self._log_response_budget(response)
        timing = self._response_timing
        self._response_timing = None
        if timing is not None and self._throughput_run.is_current():
            wire_id, sample = timing
            if wire_id == getattr(response, "response_id", None):
                response._siada_output_sample = sample
                response._siada_output_sample_owner = self._throughput_run
        response_items = [_native_item(item) for item in response.to_input_items()]
        messages = [
            item for item in response_items
            if item.get("role") == "assistant"
            and item.get("type", "message") == "message"
            and item.get("content")
        ]
        if messages:
            self._ui_history_write = asyncio.get_running_loop().run_in_executor(
                None, copy_context().run, self._write_ui_history,
                messages, self.request_identity, self._restore_generation or 0,
            )
        self._pending_response = (
            response, self.token_baseline_from_response(response),
            response_items,
        )
        logger.debug(
            "[CTX-BUILD][anchor] session=%s request=%s stage=response_staged "
            "candidate=%s response_items=%d",
            self.session_id, self.request_identity, self._pending_response[1] is not None,
            len(self._pending_response[2]),
        )
        self._response_index += 1
        # An empty response gives the SDK nothing to save. Its input is already
        # durable, so confirm that boundary while retaining reported total usage.
        if not self._pending_response[2]:
            await self.add_items([])

    def _write_ui_history(self, messages: list[dict], request_identity: str, restore_generation: int) -> None:
        try:
            self.storage.stage_assistant_messages_sync(
                messages, request_identity=request_identity, expected_restore_generation=restore_generation,
            )
        except Exception:
            # The SDK's authoritative save can still persist the response.
            logger.warning(
                "Early UI history write failed for session %s, request %s",
                self.session_id, request_identity, exc_info=True,
            )

    async def flush_ui_history(self) -> None:
        """Wait for the submitted write before formal admission or turn cleanup."""
        write = self._ui_history_write
        if write is None:
            return
        cancellation = None
        while not write.done():
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError as error:
                cancellation = error
        if self._ui_history_write is write:
            self._ui_history_write = None
        write.result()
        if cancellation is not None:
            raise cancellation

    def _durable_response_baseline(self, snapshot: dict) -> RequestTokenBaseline | None:
        """Use the actual persisted prefix, excluding tool results and later input."""
        _, baseline, expected_response = self._pending_response
        if baseline is None:
            return None
        size = len(baseline.items)
        items = snapshot["items"]
        if items[:size] != baseline.items:
            logger.info(
                "[CTX-BUILD][anchor] session=%s stage=discarded reason=request_prefix_changed",
                self.session_id,
            )
            return None
        response_items = items[size:size + len(expected_response)]

        def matching_item(item: dict) -> dict:
            item = _native_item(item)
            # The SDK may omit reasoning IDs on save. Keep every other field
            # intact, and anchor the stored IDs rather than the hook's copy.
            if item.get("type") == "reasoning":
                item.pop("id", None)
            return item

        if [matching_item(item) for item in response_items] != [matching_item(item) for item in expected_response]:
            logger.info(
                "[CTX-BUILD][anchor] session=%s stage=discarded reason=response_items_mismatch",
                self.session_id,
            )
            return None
        return replace(
            baseline, items=copy.deepcopy(items[:size + len(response_items)]),
        )

    def _check_restore_generation(self, snapshot: dict) -> None:
        """Fence in-flight runs after restore without blocking normal compaction."""
        generation = snapshot.get("restore_generation", 0)
        if self._restore_generation is None:
            self._restore_generation = generation
        elif generation != self._restore_generation:
            raise ContextVersionConflict("Effective context was restored during the SDK run")

    async def get_items(self, limit: int | None = None) -> list[dict]:
        snapshot = await self.storage.get_context_snapshot()
        self._check_restore_generation(snapshot)
        return self.storage._limit_items(snapshot["items"], limit)

    async def session_input_callback(self, history: list, new_items: list) -> list:
        """Commit new input before the first request, retaining its run identity."""
        native = [_native_item(item) for item in new_items]
        if self._input is not None and self._input != native:
            raise SessionStorageError("An effective-context bridge cannot be reused for different input")
        await self.get_items()
        self._input_message_ids = [f"{self.admission_id}:input:{index}" for index in range(len(native))]
        from siada.services.session_jsonl import input_submission

        submission = input_submission.get()
        submission_id = (
            submission[1] if submission and submission[0] is self.storage
            and len(native) == 1 and native[0].get("role") == "user" else None
        )
        await self.storage.append_context_items(
            native, message_ids=self._input_message_ids,
            expected_restore_generation=self._restore_generation,
            submission_id=submission_id,
        )
        self._input = native
        self._input_save_pending = bool(native)
        # Do not merge stale callback history after admission or a concurrent
        # compaction. The SDK still identifies the new-input persistence subset.
        return await self.get_items()

    async def input_was_committed(self) -> bool:
        """Check this attempt's durable input receipts, including compacted input."""
        if self._restore_generation is None:
            return False
        snapshot = await self.storage.get_context_snapshot()
        self._check_restore_generation(snapshot)
        receipts = snapshot.get("message_receipts", {})
        committed_count = sum(identity in receipts for identity in self._input_message_ids)
        if committed_count and committed_count != len(self._input_message_ids):
            raise SessionStorageError("SDK input admission receipts are incomplete")
        return committed_count > 0

    async def add_items(self, items: list) -> None:
        """Accept SDK saves, suppressing only this run's already admitted input."""
        await self.flush_ui_history()
        await self.get_items()
        native = [_native_item(item) for item in items]
        consumed_input = False
        if self._input_save_pending and self._input:
            prefix = native[:len(self._input)]
            if prefix == self._input:
                native = native[len(self._input):]
                consumed_input = True
            elif prefix and prefix[0] == self._input[0]:
                raise SessionStorageError("SDK input persistence does not match admitted input")
        identities = []
        for index, item in enumerate(native):
            item_type = item.get("type", item.get("role", "item"))
            stable_id = item.get("call_id") or item.get("id")
            if stable_id == FAKE_RESPONSES_ID:
                stable_id = None
            if stable_id:
                identities.append(f"{self.admission_id}:output:{item_type}:{stable_id}")
            else:
                identities.append(f"{self.admission_id}:batch:{self._batch_index}:{index}")
        pending_response = self._pending_response
        if pending_response is None:
            await self.storage.append_context_items(
                native, message_ids=identities, expected_restore_generation=self._restore_generation,
            )
        else:
            from siada.services.session_runtime_state import record_response

            # response_received advances the index before the SDK saves output.
            request = f"{self.admission_id}:request:{self._response_index - 1}"

            def commit():
                with self.storage._mutation():
                    added = self.storage.append_context_items_sync(
                        native, message_ids=identities, expected_restore_generation=self._restore_generation,
                        ui_response_identity=request if native else None,
                    )
                    snapshot = self.storage.get_context_snapshot_sync()
                    self._check_restore_generation(snapshot)
                    baseline = self._durable_response_baseline(snapshot)
                    timing = record_response(self._request_context, pending_response[0], baseline=baseline, publish=False)
                return added, baseline, timing

            # Cancellation cannot stop a worker thread. Join its transaction
            # before terminating the SDK run, then publish only its committed data.
            commit_task = asyncio.create_task(asyncio.to_thread(commit))
            cancellation = None
            try:
                while True:
                    try:
                        added, baseline, timing = await asyncio.shield(commit_task)
                        break
                    except asyncio.CancelledError as error:
                        if commit_task.cancelled():
                            raise
                        cancellation = error
            except Exception as error:
                logger.info(
                    "[CTX-BUILD][anchor] session=%s request=%s admission_id=%s "
                    "stage=response_commit_failed error_type=%s",
                    self.session_id, request, self.admission_id, type(error).__name__,
                )
                raise
            # Publish only after the outer message/usage/anchor transaction succeeds.
            state = self._request_context.session.state
            state.usage = pending_response[0].usage
            state.context_token_baseline = baseline
            self._pending_response = None
            if self._throughput_run is not None:
                self._throughput_run.committed(timing)
            logger.info(
                "[CTX-BUILD][anchor] session=%s request=%s admission_id=%s stage=response_committed "
                "anchored=%s baseline_source=%s restore_generation=%d prefix_items=%d "
                "input_tokens=%d response_tokens=%d baseline_tokens=%d "
                "reported_input_tokens=%d reported_cached_tokens=%d reported_output_tokens=%d reported_total_tokens=%d",
                self.session_id, request, self.admission_id, baseline is not None,
                "server_usage" if baseline is not None else "unavailable", self._restore_generation or 0,
                len(baseline.items) if baseline is not None else 0,
                baseline.input_tokens if baseline is not None else 0,
                baseline.response_tokens if baseline is not None else 0,
                baseline.context_tokens if baseline is not None else 0,
                pending_response[0].usage.input_tokens,
                pending_response[0].usage.input_tokens_details.cached_tokens,
                pending_response[0].usage.output_tokens, pending_response[0].usage.total_tokens,
            )
            if added and self.storage.on_items_added:
                try:
                    await self.storage.on_items_added(copy.deepcopy(added))
                except Exception as error:
                    logger.debug("Error in on_items_added hook: %s", error)
            if cancellation is not None:
                raise cancellation
        if consumed_input:
            self._input_save_pending = False
        self._batch_index += 1
        completed = {item.get("call_id") for item in native if item.get("type") == "function_call_output"}
        ready = [call_id for call_id in self._pending_checkpoints if call_id in completed]
        if ready:
            context = self._request_context
            tracker = context.session.checkpoint_tracker if context is not None and context.session else None
            if tracker is not None:
                from siada.services.session_runtime_state import save_context

                await asyncio.to_thread(save_context, context)
                snapshot = await asyncio.to_thread(self.storage.get_checkpoint_snapshot_sync)
                self._check_restore_generation(snapshot["context_snapshot"])
                for call_id in ready:
                    await asyncio.to_thread(
                        tracker.save_checkpoints, self.session_id, None, context.session.state.usage,
                        file_snapshot=snapshot, tool_call_id=call_id,
                        structured_state=snapshot["runtime_state"],
                    )
            self._pending_checkpoints = [call_id for call_id in self._pending_checkpoints if call_id not in ready]

    def queue_checkpoint(self, call_id: str) -> None:
        """Defer capture until the SDK has committed the matching tool result."""
        if call_id not in self._pending_checkpoints:
            self._pending_checkpoints.append(call_id)

    async def pop_item(self) -> dict | None:
        raise SessionStorageError("Effective-context SDK rewind requires an explicit restore transaction")

    async def clear_session(self) -> None:
        raise SessionStorageError("Effective-context reset requires an explicit restore transaction")

    def capture_pending_contexts(self, pending: list[str]) -> None:
        """Capture the exact background-notice prefix injected by RunHooks."""
        self._pending_contexts = list(pending)

    def _clear_committed_queues(self, items: list[dict]) -> None:
        """Clear only captured notices; background tasks may have added more."""
        context = self._request_context
        if context is None:
            return
        pending = context.hook_pending_contexts
        count = len(self._pending_contexts)
        captured = [{"role": "system", "content": text} for text in self._pending_contexts]
        if pending[:count] == self._pending_contexts and all(item in items for item in captured):
            del pending[:count]
        for field in _REMINDER_QUEUES:
            queued = getattr(context, field)
            if queued and all(item in items for item in queued):
                queued.clear()

    async def finalize_request_input(self, items: list[dict]) -> None:
        """Durably admit additions from both SDK hook chains before network I/O.

        Provider normalization remains downstream. Cancellation waits for the
        storage outcome; failed commits retain queues for an explicit retry.
        """
        if self._request_commit_done is not None:
            await self._request_commit_done.wait()
        if self._request_input is None or self._request_version is None:
            raise SessionStorageError("Model request did not pass the authoritative input filter")
        native = [_native_item(item) for item in items]
        size = len(self._request_input)
        if native[:size] != self._request_input:
            raise SessionStorageError("Post-filter hooks may append input but cannot rewrite admitted context")
        # The filter's 10% reserve also covers typical hook additions; it does not bound their size.
        tail = native[size:]
        if self._pending_finalization is not None and self._pending_finalization[0] == tail:
            identities = self._pending_finalization[1]
        else:
            identities = [f"{self.admission_id}:hook:{uuid.uuid4().hex}" for _ in tail]
        self._pending_finalization = (tail, identities)
        from siada.services.session_runtime_state import commit_request_state

        def commit():
            with self.storage._mutation():
                added = self.storage.append_context_items_sync(
                    tail, message_ids=identities, expected_version=self._request_version,
                    expected_restore_generation=self._restore_generation,
                )
                if self._request_context is not None and self._request_context.session is not None:
                    commit_request_state(self._request_context, self._pending_contexts,
                                         request_identity=self.request_identity)
                return added

        logger.debug(
            "[CTX-BUILD][admission] session=%s request=%s stage=hooks_pending "
            "version=%d input_items=%d hook_items=%d",
            self.session_id, self.request_identity, self._request_version, size, len(tail),
        )
        commit_done = asyncio.Event()
        self._request_commit_done = commit_done
        cancellation: asyncio.CancelledError | None = None
        try:
            commit_task = asyncio.create_task(asyncio.to_thread(commit))
            try:
                while not commit_task.done():
                    try:
                        await asyncio.shield(commit_task)
                    except asyncio.CancelledError as error:
                        cancellation = cancellation or error
                added = commit_task.result()
            except Exception as error:
                logger.debug(
                    "[CTX-BUILD][admission] session=%s request=%s stage=hooks_commit_failed error_type=%s",
                    self.session_id, self.request_identity, type(error).__name__,
                )
                if cancellation is not None:
                    raise cancellation from error
                raise
            self._clear_committed_queues(tail)
            self._request_version += bool(added)
            self._request_input = native
            self._pending_finalization = None
            self._request_token_signature = None
            if self._request_context is not None and self._request_context.session is not None:
                from siada.agent_hub.context_filter.request_token_estimator import request_token_signature

                self._request_token_signature = request_token_signature(
                    self._request_context, self._request_agent, self._request_instructions,
                    components=self._request_signature_components,
                )
            logger.debug(
                "[CTX-BUILD][admission] session=%s request=%s stage=hooks_committed "
                "version=%d items=%d hook_items=%d anchor_eligible=%s",
                self.session_id, self.request_identity, self._request_version, len(native), len(tail),
                self._request_token_signature is not None,
            )
        finally:
            self._request_commit_done = None
            commit_done.set()
        if cancellation is not None:
            raise cancellation
        if added and self.storage.on_items_added:
            await self.storage.on_items_added(copy.deepcopy(added))

    def verify_request_model(self, model: Model) -> None:
        """Reject changed counting semantics before committing hooks or sending.

        Replacing metadata cannot recover a filter's previous budget decision.
        Restart with a newly configured run so its route is counted from scratch
        when incompatible with the durable baseline. Never retry this mismatch
        as a transport failure or discard uncommitted reminder queues.
        """
        actual_info = token_counting_info_from_model(model)
        matches = actual_info == self.token_counting_info
        logger.debug(
            "[CTX-BUILD][model] session=%s request=%s status=%s model_type=%s "
            "expected_info=%s actual_info=%s",
            self.session_id, self.request_identity, "matched" if matches else "counting_mismatch",
            type(model).__name__, self.token_counting_info, actual_info,
        )
        if not matches:
            self._request_token_signature = None
            context = self._request_context
            if context is not None and getattr(context, "session", None) is not None:
                context.session.state.context_token_baseline = None
            raise SessionStorageError(
                "Request model counting semantics changed; restart with a newly configured run before sending"
            )

    def configure_run(self, config: RunConfig, *, agent: Agent | None = None) -> RunConfig:
        """Copy a run config and enforce authoritative reads around its filter.

        Custom provider/model settings are retained. A custom input callback or
        limited session read would obscure the SDK admission boundary and is
        rejected rather than guessed. The filter must not persist via legacy
        snapshot methods; prepared storage rejects those obsolete writes.
        """
        if config.session_input_callback is not None or config.session_settings is not None:
            raise ValueError("Effective context owns the session input callback and read settings")
        original_filter = config.call_model_input_filter
        from siada.agent_hub.context_filter.context_capture_filter import context_capture_filter
        from siada.agent_hub.context_filter.effective_context_filter import effective_context_filter

        if original_filter is None or original_filter is context_capture_filter:
            original_filter = effective_context_filter
        selected_model = config.model if config.model is not None else getattr(agent, "model", None)
        self.token_counting_info = (
            token_counting_info_from_model(selected_model) if isinstance(selected_model, Model)
            else provider_token_counting_info(config.model_provider, selected_model)
        )
        logger.debug(
            "[CTX-BUILD][route] session=%s request=%s source=%s configured_model=%s "
            "provider_type=%s info=%s",
            self.session_id, self.request_identity,
            "explicit_model" if isinstance(selected_model, Model) else "provider_route",
            getattr(selected_model, "model", None) if isinstance(selected_model, Model) else selected_model,
            type(config.model_provider).__name__, self.token_counting_info,
        )
        self.token_budget_model_settings = config.model_settings
        # This run uses a fixed model route and does not support handoff. Before
        # adding handoff, reevaluate per-agent model binding, counting metadata,
        # and whether model-instance caching is needed across SDK resolutions.

        async def authoritative_filter(data):
            if self._request_commit_done is not None:
                await self._request_commit_done.wait()
            self._check_restore_generation(await self.storage.get_context_snapshot())
            if self._pending_finalization is not None:
                # Recover under the previous request's context and identities,
                # using the same message/runtime-state transaction as admission.
                pending, _ = self._pending_finalization
                await self.finalize_request_input([*(self._request_input or []), *pending])
            if self._request_context is None:
                run = getattr(data.context, "throughput_run", None)
                self._throughput_run = run if (
                    run is not None and run.context is data.context
                    and not getattr(data.context, "is_subagent", False)
                ) else None
            self._request_context = data.context
            self._response_timing = None
            self._request_budget = None
            if data.context is not None:
                from siada.services.background_task_state import consume_resume_event

                await asyncio.to_thread(consume_resume_event, data.context)
                data.context.runtime_session = self
                self._pending_contexts = []
                from siada.agent_hub.context_filter.pending_user_input_filter import PendingUserInputInjector

                async def persist_queued(items, identities):
                    await self.storage.append_context_items(
                        items, message_ids=identities, expected_restore_generation=self._restore_generation,
                    )

                queued_data = copy.deepcopy(data.model_data)
                queued_data.input = []
                await PendingUserInputInjector().filter(
                    queued_data, data.agent, data.context, persist_items=persist_queued,
                )
            snapshot = await self.storage.get_context_snapshot()
            self._check_restore_generation(snapshot)
            input_items = len(snapshot["items"])
            model_data = copy.deepcopy(data.model_data)
            model_data.input = snapshot["items"]
            basic_stats: BasicCompactionStats | None = None

            def record_basic_compaction(stats: BasicCompactionStats) -> None:
                nonlocal basic_stats
                basic_stats = stats

            compaction_event = None
            if original_filter is effective_context_filter:
                if getattr(data.context, "auto_compact", False):
                    compaction_event = CompactionEvent.for_snapshot(self.storage, snapshot, trigger="automatic")
                try:
                    model_data = await effective_context_filter(
                        replace(data, model_data=model_data), on_basic_compaction=record_basic_compaction,
                        **({"compaction_event": compaction_event} if compaction_event is not None else {}),
                    )
                    if (compaction_event is not None and compaction_event.strategy is not None
                            and not compaction_event.prepared):
                        reason = compaction_event.failure_reason
                        await wait_for_compaction_write(partial(
                            compaction_event.finish, "failed" if reason else "skipped", reason or "no_replacement",
                        ))
                except BaseException as error:
                    if compaction_event is not None and compaction_event.strategy is not None:
                        await wait_for_compaction_write(partial(compaction_event.fail, error))
                    raise
            elif original_filter is not None:
                filtered = original_filter(replace(data, model_data=model_data))
                model_data = await filtered if inspect.isawaitable(filtered) else filtered
            from siada.services.compaction_recovery import log_recovery_event

            changed = model_data.input != snapshot["items"]
            if changed:
                log_recovery_event(
                    data.context, "context_commit_start", version_before=snapshot["context_version"],
                    restore_generation=snapshot.get("restore_generation", 0), output_items=len(model_data.input),
                )
            try:
                if compaction_event is not None and compaction_event.prepared:
                    version = await wait_for_compaction_write(partial(compaction_event.commit, model_data.input))
                else:
                    version = await self.storage.replace_context_items(
                        model_data.input, expected_version=snapshot["context_version"],
                    )
            except BaseException as error:
                if compaction_event is not None and compaction_event.prepared:
                    await wait_for_compaction_write(partial(compaction_event.fail, error))
                if changed:
                    log_recovery_event(
                        data.context, "context_commit_aborted",
                        status="cancelled" if isinstance(error, asyncio.CancelledError) else "failed",
                        error_type=type(error).__name__, version_before=snapshot["context_version"],
                        publication="unconfirmed",
                    )
                raise
            if changed:
                log_recovery_event(
                    data.context, "context_committed", status="committed", version_before=snapshot["context_version"],
                    version=version, restore_generation=snapshot.get("restore_generation", 0),
                    output_items=len(model_data.input),
                )
                if basic_stats is not None:
                    basic_stats.notify_committed(data.context, path="automatic")
                elif compaction_event is not None and compaction_event.prepared:
                    from siada.agent_hub.context_filter.api_message_transfer_filter import ApiMessageTransferFilter

                    ApiMessageTransferFilter.notify_compaction_committed(
                        data.context, input_items, len(model_data.input),
                    )
            self._request_input = [_native_item(item) for item in model_data.input]
            self._request_agent = data.agent
            self._request_instructions = model_data.instructions
            self._request_version = version
            if changed:
                # Compaction and other authoritative rewrites are already durable;
                # update the status bar without waiting for the next response usage.
                from siada.support.context_usage import publish_context_usage

                publish_context_usage(
                    data.context, model_data.input,
                    instructions=model_data.instructions, tools=getattr(data.agent, "tools", None),
                )
            logger.info(
                "[effective-context][request] session=%s mode=prepared source=%s "
                "admission_id=%s request_index=%d version_before=%d version=%d input_items=%d items=%d "
                "stage=filter_committed",
                self.session_id, self.storage.context_file.name, self.admission_id, self._response_index,
                snapshot["context_version"], version, input_items, len(self._request_input),
            )
            return model_data

        model_provider = config.model_provider
        if isinstance(selected_model, Model):
            # A nested ModelWrapper forwards this callback to the wrapper that
            # owns retry and stream buffering, so timing sees raw attempt events.
            selected_model = ModelWrapper(
                selected_model, before_request=self.finalize_request_input, verify_model=self.verify_request_model,
                response_timing=self.observe_response_timing,
            )
        else:
            model_provider = ModelProviderWrapper(
                model_provider, before_request=self.finalize_request_input, verify_model=self.verify_request_model,
                response_timing=self.observe_response_timing,
            )
            # Count from pure route metadata: no preliminary model construction.
            # Retain the configured name to preserve SDK implicit setting precedence.
        configured = replace(
            config,
            model=selected_model,
            model_provider=model_provider,
            session_input_callback=self.session_input_callback,
            call_model_input_filter=authoritative_filter,
        )
        logger.info(
            "[effective-context][run] session=%s mode=prepared bridge=enabled filter=%s admission_id=%s",
            self.session_id, "default" if original_filter is effective_context_filter else "custom",
            self.admission_id,
        )
        return configured
