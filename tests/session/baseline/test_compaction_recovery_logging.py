"""INFO recovery traces follow preparation, validation and publication without content."""

import asyncio
import importlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from agents import Agent
from agents.run_config import CallModelData, ModelInputData

from siada.agent_hub.context_filter import api_message_transfer_filter as transfer
from siada.agent_hub.context_filter.compaction_strategy import CompactionBudgetError, CompactionCommitError, CompactionError
from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
from siada.foundation.code_agent_context import CodeAgentContext
from siada.foundation.log_context import log_fields, log_scope
from siada.provider.token_counting import TokenCountingInfo
from siada.services import compaction_recovery as recovery
from siada.services.memory import combined_memory
from siada.services.session_storage import ContextVersionConflict, SessionStorageError
from siada.services.siada_runner import SiadaRunner
from siada.support.slash_commands import SlashCommands
from siada.tools.agent import sub_agent_compaction_filter as subagent
from siada.tools.agent.sub_agent_notifier import SubAgentItem
from siada.tools.todo.models import TodoItem
from tests.session.baseline.test_compaction_runtime_recovery import configure_compaction
from tests.session.baseline.test_default_context_cutover import run_default


_PRIVATE = "synthetic-private-source-do-not-log"


@pytest.fixture(autouse=True)
def recovery_logs(baseline, monkeypatch, caplog):
    logger = logging.getLogger(__name__)
    caplog.set_level(logging.INFO, logger=logger.name)
    for module in (
        "siada.services.compaction_recovery", "siada.services.effective_context_session",
        "siada.agent_hub.context_filter.api_message_transfer_filter",
        "siada.agent_hub.context_filter.compaction_strategy",
        "siada.tools.agent.sub_agent_compaction_filter",
    ):
        monkeypatch.setattr(importlib.import_module(module), "logger", logger)


def events(caplog, *, stage=None, path=None):
    records = [record for record in caplog.records if "[CTX-COMPACT][recovery]" in record.getMessage()]
    assert all(record.levelno == logging.INFO for record in records)
    assert all(_PRIVATE not in record.getMessage() for record in records)
    return [record.getMessage() for record in records
            if (stage is None or f"stage={stage} " in record.getMessage())
            and (path is None or f"path={path} " in record.getMessage())]


def test_recovery_identifiers_cannot_create_multiline_log_entries(caplog):
    recovery.log_recovery_event(
        SimpleNamespace(session_id="session\nnext", runtime_session=None), "test_boundary",
        request_id="request\r\nnext", status="prepared",
    )
    event = events(caplog)[0]
    assert "\n" not in event and "\r" not in event
    assert "session=session next request=request  next" in event


@pytest.mark.parametrize("todos,expected", [([], "0"), ([{"invalid": True}], "unavailable"), (None, "unavailable")])
def test_snapshot_info_reports_counts_provenance_and_unavailable_sources(caplog, todos, expected):
    context = SimpleNamespace(
        session_id="snapshot-session", todos=todos, is_subagent=False,
        sub_agent_items=[SubAgentItem(id="child", title=_PRIVATE, status="running", summary=_PRIVATE)],
        background_tasks={
            "pending": {"launch_resume_id": "old", "notification_status": "pending", "title": _PRIVATE},
            "delivered": {"notification_status": "delivered", "notification_text": _PRIVATE},
        },
        resume_event={"id": "new", "resumed_at": "2026-01-01T00:00:00Z"},
    )
    with log_scope(request_id="snapshot-request"):
        first = recovery.append_runtime_snapshot([], context, instructions=_PRIVATE)
        second = recovery.append_runtime_snapshot(first, context, instructions=_PRIVATE)
    prepared = events(caplog, stage="snapshot_prepared")
    assert len(prepared) == 2
    assert f"todo_count={expected}" in prepared[-1]
    assert "subagent_count=1 background_task_count=1 omitted_delivered_tasks=1" in prepared[-1]
    assert "replaced_snapshots=1" in prepared[-1]
    assert "session=snapshot-session request=snapshot-request" in prepared[-1]
    assert "tool_resources:unverified" in prepared[-1]
    assert len(second) == 1 and _PRIVATE in second[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["fresh", "unchanged", "unavailable", "no_builder", "memory_failure", "prompt_failure"])
async def test_instruction_info_describes_refresh_and_fallback_without_source_text(monkeypatch, caplog, case):
    context = CodeAgentContext(combined_memory=_PRIVATE)
    build = Mock(return_value=_PRIVATE)
    monkeypatch.setattr(combined_memory, "build_combined_memory", build)
    prompt = AsyncMock(return_value={"fresh": "# Refreshed", "unavailable": None}.get(case, _PRIVATE))
    agent = SimpleNamespace(get_system_prompt=prompt) if case != "no_builder" else SimpleNamespace()
    if case == "memory_failure":
        build.side_effect = OSError(_PRIVATE)
    if case == "prompt_failure":
        prompt.side_effect = RuntimeError(_PRIVATE)
    result, status = await recovery.refresh_current_instructions(context, agent, _PRIVATE)
    complete = events(caplog, stage="instructions_complete")
    assert len(complete) == 1
    assert f"status={status}" in complete[0] and "elapsed_ms=" in complete[0]
    if case.endswith("failure"):
        assert status == "stale" and result == _PRIVATE
        assert "fallback=True" in complete[0] and "error_type=" in complete[0]
        assert f"failed_stage={'memory_refresh' if case == 'memory_failure' else 'prompt_rebuild'}" in complete[0]
    elif case == "no_builder":
        assert "reason=no_prompt_builder" in complete[0]
    else:
        assert "fallback=False" in complete[0]
        assert f"changed={case != 'unchanged'}" in complete[0]
    build.assert_called_once_with(None, None, None, strict=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["memory_refresh", "prompt_rebuild"])
async def test_cancelled_instruction_rebuild_has_no_success_log(monkeypatch, caplog, stage):
    context = CodeAgentContext()
    prompt = AsyncMock(side_effect=asyncio.CancelledError())
    if stage == "memory_refresh":
        monkeypatch.setattr(combined_memory, "build_combined_memory", Mock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await recovery.refresh_current_instructions(context, SimpleNamespace(get_system_prompt=prompt), _PRIVATE)
    aborted = events(caplog, stage="instructions_aborted")
    assert len(aborted) == 1 and f"status=cancelled failed_stage={stage}" in aborted[0]
    assert not events(caplog, stage="instructions_complete")


@pytest.mark.parametrize("protocol", ["chat", "responses", "gemini"])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_budget_info_includes_target_and_exact_request_boundary(monkeypatch, caplog, protocol, offset):
    limit = 900
    input_tokens = limit + offset - 1
    accepted = offset <= 0
    strategy = SummarizeWithHeaderCompaction()
    count = Mock(return_value=input_tokens)
    monkeypatch.setattr(strategy, "_count_tokens", count)
    config = SimpleNamespace(context_window=1000)
    info = TokenCountingInfo(model_name="gpt-4o", protocol=protocol)
    kwargs = dict(counting_info=info, context=SimpleNamespace(session_id="budget-session"),
                  fixed_overhead_tokens=1, original_request_tokens=1_000)
    if accepted:
        strategy.validate_compacted_request([{"role": "user", "content": _PRIVATE}], config, **kwargs)
    else:
        with pytest.raises(CompactionBudgetError):
            strategy.validate_compacted_request([{"role": "user", "content": _PRIVATE}], config, **kwargs)
    checked = events(caplog, stage="budget_checked")
    assert len(checked) == 1 and f"status={'accepted' if accepted else 'rejected'}" in checked[0]
    assert f"request_tokens={input_tokens + 1} target_tokens=750" in checked[0]
    assert f"budget_tokens={limit} remaining_tokens={-offset}" in checked[0]
    assert f"protocol={protocol}" in checked[0]
    assert "fixed_overhead_tokens=1" in checked[0]
    count.assert_called_once()


@pytest.mark.asyncio
async def test_concurrent_instruction_logs_keep_task_local_attribution(caplog):
    gate = asyncio.Event()
    entered = []

    async def run(name):
        with log_scope(session_id=name, request_id=name + "-request"):
            async def prompt(_):
                entered.append(name)
                if len(entered) == 2:
                    gate.set()
                await gate.wait()
                return _PRIVATE
            await recovery.refresh_current_instructions(
                CodeAgentContext(is_subagent=True), SimpleNamespace(get_system_prompt=prompt), None, path="subagent",
            )

    before = log_fields()
    await asyncio.gather(run("first"), run("second"))
    assert log_fields() == before
    complete = events(caplog, stage="instructions_complete")
    assert len(complete) == 2
    for name in ("first", "second"):
        assert sum(f"session={name} request={name}-request scope=subagent" in event for event in complete) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("manual", [False, True])
async def test_main_recovery_info_orders_preparation_before_durable_commit(baseline, monkeypatch, caplog, stream, manual):
    session, history, _ = configure_compaction(baseline, monkeypatch)
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    context.todos = [TodoItem(content=_PRIVATE, active_form=_PRIVATE, status="in_progress")]
    caplog.clear()
    path = "manual" if manual else "automatic"
    if manual:
        monkeypatch.setattr(SiadaRunner, "find_session_context", lambda _: context)
        monkeypatch.setattr(SiadaRunner, "_agent_cache", {session.siada_config.agent_name: Agent(name="cached", instructions=_PRIVATE)})
        io = MagicMock()
        SlashCommands(io=io).cmd_compact(session, "")
        assert not io.print_error.called
        session.siada_config.auto_compact = False
    model = baseline.model(session, [[baseline.text("continued")]])
    await run_default(baseline, session, model, stream=stream, input=[], context=context)
    trace = events(caplog, path=path)
    stages = [event.split("stage=", 1)[1].split()[0] for event in trace]
    ordered = [
        "reconstruction_start", "instructions_start", "memory_refresh_complete", "instructions_complete",
        "snapshot_prepared", "budget_checked", "context_commit_start", "context_committed",
    ]
    assert [stages.index(stage) for stage in ordered] == sorted(stages.index(stage) for stage in ordered)
    assert len(events(caplog, stage="context_committed", path=path)) == 1
    request_ids = {event.split("request=", 1)[1].split()[0] for event in trace}
    assert len(request_ids) == 1 and "-" not in request_ids
    assert all(f"session={session.session_id}" in event for event in trace)
    if manual:
        assert next(iter(request_ids)).startswith("compact:")
    else:
        assert request_ids == {context.runtime_session.admission_id + ":request:0"}
    assert "version_before=0 version=1" in events(caplog, stage="context_committed", path=path)[0]
    assert any(recovery.is_runtime_snapshot(item) for item in model.requests[0]["input"])


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True])
async def test_failed_main_publication_logs_abort_not_commit(baseline, monkeypatch, caplog, manual):
    session, history, _ = configure_compaction(baseline, monkeypatch)
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    original = store.replace_context_items_sync

    def fail(items, **kwargs):
        if any(recovery.is_runtime_snapshot(item) for item in items):
            raise ContextVersionConflict(_PRIVATE)
        return original(items, **kwargs)

    monkeypatch.setattr(store, "replace_context_items_sync", fail)
    caplog.clear()
    if manual:
        monkeypatch.setattr(SiadaRunner, "find_session_context", lambda _: context)
        io = MagicMock()
        SlashCommands(io=io).cmd_compact(session, "")
        assert io.print_error.called
    else:
        model = baseline.model(session, [[baseline.text("must not execute")]])
        with pytest.raises(ContextVersionConflict):
            await run_default(baseline, session, model, stream=False, input=[], context=context)
        assert not model.requests
    path = "manual" if manual else "automatic"
    aborted = events(caplog, stage="context_commit_aborted", path=path)
    assert len(aborted) == 1 and "error_type=ContextVersionConflict" in aborted[0]
    assert "publication=unconfirmed" in aborted[0]
    assert not events(caplog, stage="context_committed", path=path)
    assert store.get_context_snapshot_sync()["items"] == history


@pytest.mark.asyncio
async def test_final_instruction_budget_rejection_is_distinct_from_candidate_success(baseline, monkeypatch, caplog):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    monkeypatch.setattr(combined_memory, "build_combined_memory", lambda *args, **kwargs: _PRIVATE * 100_000)

    async def prompt(self, run):
        return run.context.combined_memory or "# Old"

    monkeypatch.setattr(Agent, "get_system_prompt", prompt)
    model = baseline.model(session, [[baseline.text("continued with old context")]])
    model.supports_native_responses_items = True
    await run_default(baseline, session, model, stream=False, input=[])
    assert "status=accepted" in events(caplog, stage="budget_checked", path="candidate")[0]
    assert "status=rejected" in events(caplog, stage="budget_checked", path="automatic")[0]
    assert "failed_stage=budget" in events(caplog, stage="reconstruction_aborted")[0]
    assert len(events(caplog, stage="budget_retry", path="automatic")) == 1
    assert completion.await_count == 2
    assert len(events(caplog, stage="basic_compaction_committed")) == 1
    assert "trimmed without a summary" in model.requests[0]["input"][0]["content"][0]["text"]
    assert model.requests[0]["instructions"] == "# Old"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "cancelled", "storage"])
async def test_child_info_reports_own_scope_and_actual_commit_outcome(baseline, monkeypatch, caplog, failure):
    session, history, _ = configure_compaction(baseline, monkeypatch)
    store = subagent.InMemorySession()
    await store.add_items(history)
    child = CodeAgentContext(is_subagent=True)
    agent = Agent(name="child", instructions=_PRIVATE)
    if failure == "cancelled":
        monkeypatch.setattr(agent, "get_system_prompt", AsyncMock(side_effect=asyncio.CancelledError()))
    if failure == "storage":
        monkeypatch.setattr(store, "replace_context_items", AsyncMock(side_effect=SessionStorageError(_PRIVATE)))
    filter_ = subagent.make_sub_agent_compaction_filter(session.siada_config.llm_config, store)
    data = CallModelData(context=child, agent=agent, model_data=ModelInputData(input=history, instructions=_PRIVATE))
    caplog.clear()
    with log_scope(session_id=store.session_id, request_id="child-request"):
        if failure:
            with pytest.raises(asyncio.CancelledError if failure == "cancelled" else SessionStorageError):
                await filter_(data)
        else:
            result = await filter_(data)
            assert any(recovery.is_runtime_snapshot(item) for item in result.input)
    trace = events(caplog, path="subagent")
    assert trace and all(f"session={store.session_id} request=child-request scope=subagent" in event for event in trace)
    assert "reason=scope_or_refresh_disabled" in events(caplog, stage="memory_refresh_skipped")[0]
    if failure:
        stage = "reconstruction_aborted" if failure == "cancelled" else "context_commit_aborted"
        assert len(events(caplog, stage=stage)) == 1
        assert not events(caplog, stage="context_committed")
        assert await store.get_items() == history
    else:
        assert len(events(caplog, stage="context_committed")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_legacy_filter_logs_storage_outcome_only_after_sync(baseline, monkeypatch, caplog, failure):
    session, history, _ = configure_compaction(baseline, monkeypatch)
    context = baseline.context(session)
    filter_ = transfer.ApiMessageTransferFilter()
    checkpoint = [{"role": "user", "content": "Synthetic checkpoint"}]
    monkeypatch.setattr(filter_, "_resolve_effective_context_window", lambda _: None)
    monkeypatch.setattr(filter_, "_build_real_message_state", AsyncMock(return_value=(history, 100, 0, "signature")))
    monkeypatch.setattr(filter_, "_try_compact_real_api_messages", AsyncMock(return_value=checkpoint))
    sync = Mock(side_effect=SessionStorageError(_PRIVATE) if failure else None)
    monkeypatch.setattr(filter_, "_sync_api_message_to_file", sync)
    caplog.clear()
    data = ModelInputData(input=history, instructions=_PRIVATE)
    agent = Agent(name="legacy", instructions=_PRIVATE)
    if failure:
        with pytest.raises(CompactionCommitError):
            await filter_.filter(data, agent, context)
        assert data.input == history
    else:
        await filter_.filter(data, agent, context)
    sync.assert_called_once()
    stage = "context_commit_aborted" if failure else "context_committed"
    assert len(events(caplog, stage=stage, path="legacy")) == 1
    if failure:
        assert not events(caplog, stage="context_committed", path="legacy")
    else:
        assert "storage=legacy" in events(caplog, stage=stage, path="legacy")[0]
