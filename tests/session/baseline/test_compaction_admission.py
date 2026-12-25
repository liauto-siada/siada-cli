"""Offline compaction admission and bounded recovery at the SDK boundary."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from agents import Agent, FunctionTool
from agents.run_config import CallModelData, ModelInputData

from siada.agent_hub.context_filter import api_message_transfer_filter as transfer
from siada.agent_hub.context_filter import basic_compaction as basic
from siada.agent_hub.context_filter import compaction_strategy as shared
from siada.agent_hub.context_filter import request_token_estimator as estimator
from siada.agent_hub.context_filter import utils
from siada.agent_hub.context_filter.compaction_strategy import CompactionBudgetError
from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
from siada.provider import provider_factory
from siada.provider.token_counting import TokenCountingInfo
from siada.services import compaction_recovery
from siada.services import session_jsonl
from siada.services.compaction_recovery import is_runtime_snapshot
from siada.services.siada_runner import SiadaRunner
from siada.services.session_storage import ContextVersionConflict
from siada.support.slash_commands import SlashCommands
from siada.tools.agent import sub_agent_compaction_filter as subagent
from tests.session.baseline.test_default_context_cutover import run_default


_REAL_TRY_COMPACT = transfer.ApiMessageTransferFilter._try_compact_real_api_messages


@pytest.fixture
def compact_request(baseline, monkeypatch):
    session = baseline.session()
    config = session.siada_config.llm_config
    config.context_window, config.provider = 100_000, "synthetic"
    context = baseline.context(session)
    strategy = SummarizeWithHeaderCompaction(recent_tokens=600)
    monkeypatch.setattr(transfer, "get_compaction_strategy", lambda _: strategy)
    monkeypatch.setattr(shared, "get_compaction_strategy", lambda _: strategy)
    monkeypatch.setattr(transfer.ApiMessageTransferFilter, "_try_compact_real_api_messages", _REAL_TRY_COMPACT)

    def provider(_):
        return SimpleNamespace(get_token_counting_info=lambda model: TokenCountingInfo(model, "responses"))

    monkeypatch.setattr(provider_factory, "get_provider", provider)
    optional = {"role": "user", "content": "Recent but optional"}
    required = [
        {"role": "user", "content": "Latest explicit request"},
        *[{"type": "function_call", "call_id": name, "name": "read", "arguments": "{}"} for name in ("a", "b")],
        *[{"type": "function_call_output", "call_id": name, "output": name} for name in ("b", "a")],
    ]
    history = [{"role": "user", "content": "Original scope"}, optional, *required]
    summary = AsyncMock(return_value="<context>Carry the task forward.</context>")
    monkeypatch.setattr(strategy, "call_llm_to_compact", summary)
    return session, context, strategy, summary, history, optional, required


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("storage", ["json", "jsonl"])
@pytest.mark.parametrize("scenario", ["above_target", "retry_fits", "fallback", "blocked", "empty", "rebuild_failed"])
async def test_automatic_compaction_only_sends_an_admissible_request(
    baseline, monkeypatch, compact_request, stream, scenario, storage,
):
    session, context, strategy, summary, history, optional, required = compact_request
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    if storage == "jsonl":
        store.migrate_to_jsonl_sync()
    before = await store.get_context_snapshot()
    original_tokens = 90_000 if scenario in {"fallback", "rebuild_failed"} else 98_000
    monkeypatch.setattr(estimator, "calculate_tokens", lambda _, value, **kwargs: original_tokens if isinstance(value, list) else 0)

    def count(items, _):
        if not any(strategy.checkpoint_kind(item) == "checkpoint" for item in items):
            return len(items) * 100
        fits = scenario in {"above_target", "rebuild_failed"} or (scenario == "retry_fits" and optional not in items)
        return (80_000 if fits else 88_000) + 3_000 * any(is_runtime_snapshot(item) for item in items)

    monkeypatch.setattr(strategy, "_count_tokens", count)
    if scenario == "empty":
        summary.return_value = None
    if scenario == "rebuild_failed":
        monkeypatch.setattr(compaction_recovery, "refresh_current_instructions", AsyncMock(side_effect=RuntimeError))
    model = baseline.model(session, [[baseline.text("Continued")]])
    model.supports_native_responses_items = True
    committed = []
    get_response = model._next

    async def observe_commit(instructions, items):
        committed.append((await store.get_context_snapshot())["items"])
        if storage == "jsonl" and scenario in {"above_target", "retry_fits"}:
            _, rows = session_jsonl.read_history(store.history_file, store.session_id)
            assert rows[-1]["payload"]["status"] == "committed"
        return await get_response(instructions, items)

    monkeypatch.setattr(model, "_next", observe_commit)

    if scenario in {"blocked", "empty"}:
        with pytest.raises(CompactionBudgetError, match=r"Original request.*98000 > 90000"):
            await run_default(baseline, session, model, stream=stream, input=[], context=context)
        assert not model.requests
        assert await store.get_context_snapshot() == before
    else:
        await run_default(baseline, session, model, stream=stream, input=[], context=context)
        sent = model.requests[0]["input"]
        if scenario in {"fallback", "rebuild_failed"}:
            assert sent == history
            assert model.requests[0]["instructions"] == "# Test"
        else:
            assert sum(is_runtime_snapshot(item) for item in sent) == 1
            assert required == sent[-6:-1]
            assert (optional in sent) is (scenario == "above_target")
            assert committed == [sent]

    assert (await store.get_history_items())[:len(history)] == history
    retained = [call.kwargs["retained_recent"] for call in summary.await_args_list]
    expected_retained = [[optional, *required]]
    if scenario in {"retry_fits", "fallback", "blocked"}:
        expected_retained.append(required)
    assert retained == expected_retained
    if storage == "jsonl":
        _, rows = session_jsonl.read_history(store.history_file, store.session_id)
        started, finished = [row for row in rows if row["type"].startswith("context.compaction.")]
        assert started["type"] == "context.compaction.started"
        assert finished["type"] == "context.compaction.finished"
        assert started["payload"]["trigger"] == "automatic"
        assert started["payload"]["compaction_id"] == finished["payload"]["compaction_id"]
        assert finished["payload"]["status"] == (
            "committed" if scenario in {"above_target", "retry_fits"} else "failed"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_jsonl_summary_cancellation_keeps_the_previous_context(
    baseline, monkeypatch, compact_request, stream,
):
    session, context, strategy, summary, history, _, _ = compact_request
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    store.migrate_to_jsonl_sync()
    before = await store.get_context_snapshot()
    monkeypatch.setattr(
        estimator, "calculate_tokens", lambda _, value, **kwargs: 80_000 if isinstance(value, list) else 0,
    )
    monkeypatch.setattr(strategy, "_count_tokens", lambda items, _: len(items) * 100)
    ready = asyncio.Event()
    recorded = asyncio.Event()
    loop = asyncio.get_running_loop()
    finish = store.finish_compaction

    def observe_finish(*args, **kwargs):
        finish(*args, **kwargs)
        loop.call_soon_threadsafe(recorded.set)

    monkeypatch.setattr(store, "finish_compaction", observe_finish)

    async def wait_for_cancel(*_args, **_kwargs):
        ready.set()
        await asyncio.Future()

    summary.side_effect = wait_for_cancel
    model = baseline.model(session, [[baseline.text("Must not be called")]])
    model.supports_native_responses_items = True
    task = asyncio.create_task(run_default(baseline, session, model, stream=stream, input=[], context=context))
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.wait_for(recorded.wait(), timeout=5)
    assert not model.requests
    assert await store.get_context_snapshot() == before
    _, rows = session_jsonl.read_history(store.history_file, store.session_id)
    started, finished = rows[-2:]
    assert started["type"] == "context.compaction.started"
    assert started["payload"]["compaction_id"] == finished["payload"]["compaction_id"]
    assert finished["type"] == "context.compaction.finished"
    assert finished["payload"]["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_legacy_filter_propagates_oversize_fallback(baseline, monkeypatch, compact_request, stream):
    session, context, strategy, summary, history, _, _ = compact_request
    await session.openai_session.add_items(history)
    monkeypatch.setattr(transfer, "calculate_tokens", lambda _, value, **kwargs: 92_000 if isinstance(value, list) else 0)
    monkeypatch.setattr(strategy, "_count_tokens", lambda items, _: len(items) * 50)
    model = baseline.model(session, [[baseline.text("Model must not be called")]])
    model.supports_native_responses_items = True

    with pytest.raises(CompactionBudgetError, match=r"Original request.*92000 > 90000"):
        await baseline.run(session, model, stream=stream, input=[], context=context)

    summary.assert_not_awaited()
    assert not model.requests
    assert not (session.openai_session.session_folder / "api_messages.json").exists()
    assert await session.openai_session.get_history_items() == history


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fail_write", [False, True])
async def test_legacy_basic_trim_is_only_sent_after_successful_write(
    baseline, monkeypatch, compact_request, stream, fail_write,
):
    session, context, strategy, summary, history, _, required = compact_request
    await session.openai_session.add_items(history)
    summary.side_effect = RuntimeError("synthetic summary failure")

    def estimate(_, value, **kwargs):
        if isinstance(value, str):
            return 100
        return sum(97_000 if item == history[0] else 1_000 for item in value)

    monkeypatch.setattr(transfer, "calculate_tokens", estimate)
    monkeypatch.setattr(basic, "calculate_tokens", estimate)
    monkeypatch.setattr(strategy, "_count_tokens", lambda items, _: len(items) * 500)
    notice = session.siada_config.io.print_compaction_notice

    def sync(self, _, items, *args, **kwargs):
        assert not any(args[0].startswith("Basic compaction:") for args, _ in notice.call_args_list)
        assert shared.CompactionStrategy.checkpoint_kind(items[0]) == "basic_trim"
        if fail_write:
            raise OSError("synthetic write failure")

    monkeypatch.setattr(transfer.ApiMessageTransferFilter, "_sync_api_message_to_file", sync)
    model = baseline.model(session, [[baseline.text("Continued")]])
    if fail_write:
        with pytest.raises(shared.CompactionCommitError):
            await baseline.run(session, model, stream=stream, input=[], context=context)
        assert not model.requests
    else:
        await baseline.run(session, model, stream=stream, input=[], context=context)
        assert model.requests[0]["input"][-6:-1] == required
    basic_notices = [args[0] for args, _ in notice.call_args_list if args[0].startswith("Basic compaction:")]
    assert len(basic_notices) == int(not fail_write)


@pytest.mark.asyncio
@pytest.mark.parametrize("path,reject_both,oversize", [
    ("manual", False, False), ("manual", True, False),
    ("subagent", False, False), ("subagent", True, False), ("subagent", True, True),
])
async def test_other_compaction_entrypoints_retry_once_before_publishing(
    baseline, monkeypatch, compact_request, path, reject_both, oversize,
):
    session, context, strategy, summary, history, optional, required = compact_request
    validate = strategy.validate_compacted_request
    first = True

    def reject_first(messages, *args, **kwargs):
        nonlocal first
        if first:
            first = False
            assert optional in messages
            raise CompactionBudgetError("synthetic candidate above the limit")
        assert optional not in messages
        if reject_both:
            raise CompactionBudgetError("synthetic candidate still above the limit")
        validate(messages, *args, **kwargs)

    monkeypatch.setattr(strategy, "validate_compacted_request", Mock(side_effect=reject_first))
    monkeypatch.setattr(strategy, "_count_tokens", lambda items, _: len(items) * 100)
    agent = Agent(name="test", instructions="# Test")
    if path == "manual":
        store = session.openai_session
        await store.add_items(history)
        await store.migrate_legacy_context(allow_history_only=True)
        monkeypatch.setattr(SiadaRunner, "find_session_context", lambda _: context)
        monkeypatch.setattr(SiadaRunner, "_agent_cache", {session.siada_config.agent_name: agent})
        io = MagicMock()
        SlashCommands(io=io).cmd_compact(session, "")
        assert io.print_error.called is reject_both
        snapshot = await store.get_context_snapshot()
        assert snapshot["context_version"] == int(not reject_both)
        items = snapshot["items"]
    else:
        child = subagent.InMemorySession()
        await child.add_items(history)
        monkeypatch.setattr(subagent, "_STRATEGY", strategy)
        monkeypatch.setattr(strategy, "should_compact", lambda *_: True)
        if oversize:
            monkeypatch.setattr(subagent, "calculate_tokens", lambda _, value, **kwargs: 98_000 if value == history else 0)
            monkeypatch.setattr(shared, "calculate_tokens", lambda *_args, **_kwargs: 0)
        filter_ = subagent.make_sub_agent_compaction_filter(context.model_run_config, child, compaction_prompt="generic")
        data = CallModelData(
            agent=agent, context=context, model_data=ModelInputData(input=history, instructions="# Test"),
        )
        if oversize:
            with pytest.raises(CompactionBudgetError, match=r"Original request.*98000 > 90000"):
                await filter_(data)
            items = await child.get_items()
        else:
            result = await filter_(data)
            items = await child.get_items()
            assert result.input == items
    assert summary.await_count == 2
    if reject_both:
        assert items == history
        return
    assert items[-6:-1] == required
    assert optional not in items
    assert sum(is_runtime_snapshot(item) for item in items) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("route", ["chat", "responses", "gemini", "anthropic"])
@pytest.mark.parametrize("failure", ["summary", "over_budget", "commit_conflict", "cannot_trim"])
@pytest.mark.parametrize("storage", ["json", "jsonl"])
async def test_basic_fallback_is_notified_only_after_versioned_commit(
    baseline, compact_request, monkeypatch, stream, route, failure, storage,
):
    session, context, strategy, summary, history, optional, required = compact_request
    oversized = required[0] if failure == "cannot_trim" else history[0]
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    if storage == "jsonl":
        store.migrate_to_jsonl_sync()
    notice = session.siada_config.io.print_compaction_notice
    notices_seen_at_commit = []

    def check_commit():
        notices_seen_at_commit.append([args[0] for args, _ in notice.call_args_list])
        if failure == "commit_conflict":
            raise ContextVersionConflict("synthetic version conflict")

    if storage == "jsonl":
        sync_commit = store.replace_context_items_sync

        def observe_sync_commit(items, **kwargs):
            check_commit()
            return sync_commit(items, **kwargs)

        monkeypatch.setattr(store, "replace_context_items_sync", observe_sync_commit)
    else:
        async_commit = store.replace_context_items

        async def observe_async_commit(items, **kwargs):
            check_commit()
            return await async_commit(items, **kwargs)

        monkeypatch.setattr(store, "replace_context_items", observe_async_commit)
    model = baseline.model(session, [[baseline.text("Continued")]])
    model.supports_native_responses_items = route in {"responses", "gemini"}
    if route == "gemini":
        model.request_protocol, model.replay_domain = "gemini", "synthetic-domain"
    if route == "anthropic":
        model.model = "claude-sonnet-4.6"
    protocol = "chat" if route == "anthropic" else route

    def estimate(_, items, *, counting_info, **kwargs):
        assert counting_info.protocol == protocol
        if isinstance(items, str):
            return 0
        return sum(96_000 if item == oversized else 200 for item in items)

    monkeypatch.setattr(estimator, "calculate_tokens", estimate)
    monkeypatch.setattr(basic, "calculate_tokens", estimate)
    monkeypatch.setattr(strategy, "_count_tokens", lambda items, _: (
        96_000 if any(strategy.checkpoint_kind(item) == "checkpoint" for item in items) else len(items) * 100
    ))
    if failure != "over_budget":
        summary.side_effect = RuntimeError("synthetic summary failure")
    before = await store.get_context_snapshot()
    if failure == "commit_conflict":
        with pytest.raises(ContextVersionConflict):
            await run_default(baseline, session, model, stream=stream, input=[], context=context)
        assert not model.requests
        assert await store.get_context_snapshot() == before
    elif failure == "cannot_trim":
        with pytest.raises(CompactionBudgetError, match="Original request exceeds the request budget"):
            await run_default(baseline, session, model, stream=stream, input=[], context=context)
        assert not model.requests
        assert not notices_seen_at_commit
        assert await store.get_context_snapshot() == before
    else:
        await run_default(baseline, session, model, stream=stream, input=[], context=context)
        wire = model.requests[0]["input"]
        assert wire[1:-1] == [optional, *required]
        assert is_runtime_snapshot(wire[-1])
        assert "trimmed without a summary" in wire[0]["content"][0]["text"]
        assert (await store.get_items())[:len(wire)] == wire
    if failure != "cannot_trim":
        assert notices_seen_at_commit
        assert not any(text.startswith("Basic compaction:") for text in notices_seen_at_commit[0])
    basic_notices = [args[0] for args, _ in notice.call_args_list if args[0].startswith("Basic compaction:")]
    assert len(basic_notices) == (0 if failure in {"commit_conflict", "cannot_trim"} else 1)
    assert summary.await_count == (2 if failure == "over_budget" else 1)
    assert (await store.get_history_items())[:len(history)] == history
    if storage == "jsonl":
        _, rows = session_jsonl.read_history(store.history_file, store.session_id)
        started, finished = [row["payload"] for row in rows if row["type"].startswith("context.compaction.")]
        assert started["compaction_id"] == finished["compaction_id"]
        if failure in {"commit_conflict", "cannot_trim"}:
            assert finished["status"] == "failed"
        else:
            assert finished["status"] == "committed"
            assert finished["strategy"] == "basic"


@pytest.mark.asyncio
@pytest.mark.parametrize("multipart", [False, True])
async def test_subagent_basic_fallback_only_shortens_string_tool_results(
    baseline, compact_request, monkeypatch, multipart,
):
    session, context, strategy, summary, _, _, required = compact_request
    context.model_run_config.context_window = 1_000
    context.is_subagent = True
    payload = "head-" + "text " * 1_000 + "-tail"
    image = {"type": "input_image", "image_url": "https://synthetic.invalid/image.png"}
    original_output = [
        {"type": "input_text", "text": payload[:2500]}, image,
        {"type": "input_text", "text": payload[2500:]},
    ] if multipart else payload
    history = [*required[:-1], {**required[-1], "output": original_output}]
    child = subagent.InMemorySession()
    await child.add_items(history)
    attempt = AsyncMock(side_effect=RuntimeError("synthetic summary failure"))

    def estimate(_, value, **kwargs):
        if isinstance(value, str):
            return 50
        def output_size(output):
            if isinstance(output, list):
                return sum(20 + len(block.get("text", "")) for block in output)
            return len(output)

        return sum(50 + output_size(item.get("output", "")) for item in value)

    for module in (basic, subagent):
        monkeypatch.setattr(module, "calculate_tokens", estimate)
    monkeypatch.setattr(strategy, "compact", attempt)
    monkeypatch.setattr(subagent, "_STRATEGY", strategy)
    filter_ = subagent.make_sub_agent_compaction_filter(context.model_run_config, child, compaction_prompt="generic")
    data = CallModelData(
        agent=Agent(name="test"), context=context, model_data=ModelInputData(input=history, instructions="# Test"),
    )
    if multipart:
        before = deepcopy(await child.get_items())
        with pytest.raises(CompactionBudgetError, match="Original request exceeds the request budget"):
            await filter_(data)
        assert await child.get_items() == before
    else:
        result = await filter_(data)
        assert result.input == await child.get_items()
        assert result.input[1:-2] == required[:-1]
        shortened = result.input[-2]
        assert shortened["call_id"] == required[-1]["call_id"]
        output = shortened["output"]
        assert output.startswith("head-") and output.endswith("-tail")
        assert output.count("truncated") == 1
    assert history[-1]["output"] == original_output
    notices = session.siada_config.io.print_compaction_notice.call_args_list
    assert any(args[0].startswith("Basic compaction:") for args, _ in notices) is (not multipart)
    attempt.assert_awaited_once()
    summary.assert_not_awaited()


@pytest.mark.parametrize("checkpoint_fits", [True, False])
def test_consecutive_basic_trims_keep_only_latest_checkpoint_and_marker(monkeypatch, checkpoint_fits):
    strategy = SummarizeWithHeaderCompaction()
    earlier = strategy.create_compressed_message_history("<context>Earlier checkpoint</context>", [])[0]
    latest = strategy.create_compressed_message_history("<context>Latest checkpoint</context>", [])[0]
    latest["provider_data"]["siada_compaction"]["retained_request_count"] = 99
    config = SimpleNamespace(context_window=100_000)
    route = TokenCountingInfo("synthetic", "responses")

    def estimate(_, items, **kwargs):
        return sum(
            96_000 if item.get("content") == "oversized optional history" or (item == latest and not checkpoint_fits)
            else 100 for item in items
        )

    monkeypatch.setattr(basic, "calculate_tokens", estimate)
    original = [earlier, latest]
    for turn in range(2):
        request = {"role": "user", "content": f"Continue with request {turn}"}
        original = [*original, {"role": "user", "content": "oversized optional history"}, request]
        candidate, stats = basic.try_basic_compaction(
            original, config, route, tokens_before=estimate(None, original), fixed_overhead=0,
            instructions="# Test", context=None, path="automatic",
        )
        assert [strategy.checkpoint_kind(item) for item in candidate] == (
            ["checkpoint", "basic_trim", None, "runtime_snapshot"] if checkpoint_fits
            else ["basic_trim", None, "runtime_snapshot"]
        )
        if checkpoint_fits:
            assert candidate[0] == latest
            assert candidate[0]["provider_data"]["siada_compaction"]["retained_request_count"] == 99
        assert candidate[-2] == request
        assert candidate[-3]["provider_data"]["siada_compaction"]["retained_request_count"] == 1
        assert stats.after_tokens <= 90_000
        original = candidate


@pytest.mark.parametrize(("model", "preserve_reasoning"), [
    ("gpt-4o", True),
    ("anthropic/oceanbase-claude-fable-5-2", False),
])
def test_basic_compaction_strips_prefix_bound_reasoning_only_for_anthropic(
    monkeypatch, model, preserve_reasoning,
):
    config = SimpleNamespace(model_name=model, context_window=100_000)
    route = TokenCountingInfo(model, "chat")
    latest = {"role": "user", "content": "Latest explicit request"}
    reasoning = {
        "type": "reasoning",
        "id": "rs-claude",
        "encrypted_content": "synthetic-signature",
        "provider_data": {"thinking_blocks": [{
            "type": "redacted_thinking", "data": "synthetic-redacted-data",
        }]},
    }
    pair = [
        {"type": "function_call", "call_id": "latest", "name": "read", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "latest", "output": "retained evidence"},
    ]
    original = [
        {"role": "user", "content": "oversized optional history"},
        latest, reasoning, *pair,
    ]
    snapshot = deepcopy(original)

    def estimate(_, items, **kwargs):
        return sum(96_000 if item.get("content") == "oversized optional history" else 100 for item in items)

    monkeypatch.setattr(basic, "calculate_tokens", estimate)
    candidate, stats = basic.try_basic_compaction(
        original, config, route, tokens_before=estimate(None, original), fixed_overhead=0,
        instructions="# Test", context=None, path="automatic",
    )

    assert shared.CompactionStrategy.checkpoint_kind(candidate[0]) == "basic_trim"
    assert all(item in candidate for item in [latest, *pair])
    assert (reasoning in candidate) is preserve_reasoning
    assert stats.after_tokens <= 90_000
    assert original == snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["chat", "responses", "gemini"])
async def test_subagent_counts_local_tool_schemas_toward_hard_limit(baseline, monkeypatch, route):
    name = "gemini-3.5-flash" if route == "gemini" else "gpt-4o"
    config = SimpleNamespace(model_name=name, context_window=1_000)
    info = TokenCountingInfo(name, route)
    monkeypatch.setattr(subagent, "token_counting_info_from_config", lambda _: info)
    monkeypatch.setattr(subagent, "resolve_compaction_prompt", lambda *_: "generic")
    compact = AsyncMock(return_value=shared.CompactionResult(messages=[], reason="no_compressible_history"))
    monkeypatch.setattr(subagent._STRATEGY, "compact", compact)
    tool = FunctionTool(
        name="synthetic_tool", description=" repeated" * 2_000,
        params_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
        on_invoke_tool=AsyncMock(),
    )
    child = subagent.InMemorySession()
    input_items = [{"role": "user", "content": "Continue"}]
    await child.add_items(input_items)
    data = CallModelData(
        agent=Agent(name="test", tools=[tool]), context=None,
        model_data=ModelInputData(input=input_items, instructions="# Test"),
    )

    with pytest.raises(CompactionBudgetError, match="Original request exceeds the request budget"):
        await subagent.make_sub_agent_compaction_filter(config, child)(data)

    assert compact.await_args.kwargs["fixed_overhead_tokens"] > 900
    assert await child.get_items() == input_items


@pytest.mark.asyncio
@pytest.mark.parametrize(("protocol", "model"), [
    pytest.param("chat", "gpt-4o", id="chat"),
    pytest.param("responses", "gpt-4o", id="responses"),
    pytest.param("chat", "claude-sonnet-4.6", id="anthropic"),
])
@pytest.mark.parametrize("expected_tokens", [900, 901])
async def test_subagent_matches_main_full_recount_at_request_limit(
    monkeypatch, compact_request, protocol, model, expected_tokens,
):
    _, context, strategy, summary, _, _, _ = compact_request
    config = context.model_run_config
    config.model_name, config.context_window = model, 1_000
    info = TokenCountingInfo(config.model_name, protocol)
    context.runtime_session = SimpleNamespace(token_counting_info=info)
    monkeypatch.setattr(subagent, "token_counting_info_from_config", lambda _: info)
    monkeypatch.setattr(subagent, "_STRATEGY", strategy)

    def raw_count(*, model, text=None, messages=None, tools=None):
        assert model == info.model_name
        if text is not None:
            return len(text)
        message_tokens = 10 if messages[0]["content"] == "x" else 9
        return message_tokens + (809 if tools else 0)

    monkeypatch.setattr(utils.local_tokenizer, "count_messages", raw_count)
    monkeypatch.setattr(utils.local_tokenizer, "count_text", lambda model, text: raw_count(model=model, text=text))
    tool = FunctionTool(
        name="lookup", description="Look up a value",
        params_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
        on_invoke_tool=AsyncMock(),
    )
    agent = Agent(name="test", tools=[tool])
    items = [{"role": "user", "content": "Continue"}]
    instructions = "a" if expected_tokens == 900 else "ab"
    tokens = estimator.estimate_request_tokens(context, agent, items, instructions)
    assert tokens == expected_tokens
    child = subagent.InMemorySession()
    await child.add_items(items)
    data = CallModelData(agent=agent, context=context, model_data=ModelInputData(input=items, instructions=instructions))
    filter_ = subagent.make_sub_agent_compaction_filter(config, child, compaction_prompt="generic")

    if expected_tokens == 901:
        with pytest.raises(CompactionBudgetError, match=r"901 > 900"):
            await filter_(data)
    else:
        assert (await filter_(data)).input == items
    summary.assert_not_awaited()
    assert await child.get_items() == items


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_summary", [True, False])
async def test_subagent_below_hard_limit_trims_only_after_summary_failure(monkeypatch, compact_request, empty_summary):
    _, context, strategy, summary, history, _, required = compact_request
    context.is_subagent = True
    items = history if empty_summary else [required[0]]
    child = subagent.InMemorySession()
    await child.add_items(items)
    summary.return_value = None
    monkeypatch.setattr(subagent, "_STRATEGY", strategy)

    def estimate(_, value, **kwargs):
        if isinstance(value, str):
            return 15
        if value == items:
            return 49_500
        return sum(49_300 if item == history[0] else 20 for item in value)

    monkeypatch.setattr(subagent, "calculate_tokens", estimate)
    monkeypatch.setattr(basic, "calculate_tokens", estimate)
    monkeypatch.setattr(strategy, "_count_tokens", lambda value, _: estimate(None, value))
    trim = Mock(wraps=basic.try_basic_compaction)
    monkeypatch.setattr(basic, "try_basic_compaction", trim)
    data = CallModelData(agent=Agent(name="test"), context=context, model_data=ModelInputData(input=items, instructions="# Test"))

    result = await subagent.make_sub_agent_compaction_filter(context.model_run_config, child, compaction_prompt="generic")(data)

    if empty_summary:
        summary.assert_awaited_once()
        trim.assert_called_once()
        assert trim.call_args.kwargs["tokens_before"] == 49_515
        assert strategy.checkpoint_kind(result.input[0]) == "basic_trim"
        assert history[0] not in result.input and required == result.input[-6:-1]
    else:
        summary.assert_not_awaited()
        trim.assert_not_called()
        assert result.input == items
    assert await child.get_items() == result.input
