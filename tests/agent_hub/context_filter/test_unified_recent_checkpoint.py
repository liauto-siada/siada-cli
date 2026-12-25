"""Shared retention, provenance, rolling updates, and failure contracts."""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from siada.agent_hub.context_filter.compaction_strategy import CompactionError, get_compaction_strategy
from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
from siada.agent_hub.context_filter.turn_prune_compaction_strategy import TurnPruneSummaryCompaction
from siada.agent_hub.context_filter.recent_history import retention_budget
from tests.session.baseline.conftest import baseline


CONFIG = SimpleNamespace(model_name="gpt-4o", context_window=10_000, provider="synthetic")


def user(text, cost=100):
    return {"role": "user", "content": text, "cost": cost}


def tool(identity, cost=100):
    return [
        {"type": "function_call", "call_id": identity, "name": "read", "arguments": "{}", "cost": cost},
        {"type": "function_call_output", "call_id": identity, "output": f"Evidence {identity}", "cost": cost},
    ]


@pytest.fixture(params=[SummarizeWithHeaderCompaction, TurnPruneSummaryCompaction])
def strategy(request, monkeypatch):
    strategy = request.param(recent_tokens=500)
    monkeypatch.setattr(strategy, "_count_tokens", lambda items, config: sum(item.get("cost", 100) for item in items))
    return strategy


def test_budget_defaults_and_overhead():
    assert retention_budget(10_000).target == 1_500
    assert retention_budget(1_000_000).target == 16_384
    budget = retention_budget(10_000, 2_000, 99_999)
    assert (budget.target, budget.hard_limit) == (4_000, 7_000)
    for value in [True, 0, -1, 1.5, "100"]:
        with pytest.raises(ValueError):
            retention_budget(10_000, configured=value)


def test_latest_request_is_retained_separately_from_long_tool_history(strategy):
    history = [user("Original scope"), user("Correction: phase one only")]
    for index in range(20):
        history += tool(str(index))
    kept, replaced = strategy.select_recent_history(history, CONFIG)
    assert kept == [history[1], *history[-4:]]
    assert history[0] in replaced
    assert history[2:-4] == replaced[1:]
    assert all(item not in replaced for item in kept)


@pytest.mark.parametrize("kind", ["function", "apply_patch", "custom_tool"])
def test_parallel_interleaved_and_unfinished_groups_stay_atomic(strategy, kind):
    history = [user("Earlier"), user("Latest request")]
    group = [
        {"type": "reasoning", "summary": [], "cost": 100},
        {"type": f"{kind}_call", "call_id": "a", "cost": 100},
        {"type": f"{kind}_call", "call_id": "b", "cost": 100},
        {"type": f"{kind}_call_output", "call_id": "a", "cost": 100},
        user("Interleaved correction"),
    ]
    for finished in (False, True):
        current = history + group + ([{"type": f"{kind}_call_output", "call_id": "b", "cost": 100}] if finished else [])
        kept, replaced = strategy.select_recent_history(current, CONFIG)
        assert all(item in kept for item in group)
        assert all(item not in replaced for item in group)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["function", "apply_patch", "custom_tool"])
@pytest.mark.parametrize("output_order", [("a", "b", "c"), ("c", "a", "b"), ("b", "c", "a")])
@pytest.mark.parametrize("completed", [0, 1, 2, 3])
async def test_compaction_preserves_whole_parallel_group_with_partial_or_reordered_results(
    strategy, monkeypatch, kind, output_order, completed,
):
    previous = [user("Previous scope"), *tool("older"), *tool("old")]
    latest_request = user("Read three files in parallel")
    group = [
        {"type": "reasoning", "summary": [], "cost": 100},
        {"role": "assistant", "content": "Inspect the three files", "cost": 100},
        *[{"type": f"{kind}_call", "call_id": identity, "cost": 100} for identity in ("a", "b", "c")],
    ]
    for identity in output_order[:completed]:
        group.append({"type": f"{kind}_call_output", "call_id": identity, "output": identity, "cost": 100})
        if identity == output_order[0]:
            group.append(user("Correction while tools run: do not modify files"))
    history = [*previous, latest_request, *group]
    original = copy.deepcopy(history)
    completion = AsyncMock(return_value="<context>Older work</context>")
    monkeypatch.setattr(strategy, "call_llm_to_compact", completion)

    result = await strategy.compact(CONFIG, history)

    assert result.compacted
    # Exercise the actual compaction path, not just a no-op pair check. Every
    # call remains even when none or only some of the results have arrived.
    retained_group = result.messages[-len(group):]
    assert retained_group == group
    calls = {item["call_id"] for item in retained_group if item.get("type") == f"{kind}_call"}
    results = {item["call_id"] for item in retained_group if item.get("type") == f"{kind}_call_output"}
    assert calls == {"a", "b", "c"}
    assert results == set(output_order[:completed])
    source = completion.await_args.args[1]
    assert all(item not in source for item in group)
    assert all(item in source for item in previous[:3])
    # Until the new group finishes, the latest completed group is also
    # mandatory. Both its call and output must stay on the same side.
    assert all(item in source for item in previous[-2:]) is (completed == 3)
    assert all(item in result.messages for item in previous[-2:]) is (completed < 3)
    assert completion.await_args.kwargs["retained_recent"][-len(group):] == group
    assert history == original


@pytest.mark.asyncio
async def test_claude_compaction_drops_prefix_bound_reasoning_from_retained_tail(strategy, monkeypatch):
    from siada.provider.token_counting import TokenCountingInfo

    config = SimpleNamespace(
        model_name="anthropic/oceanbase-claude-fable-5-2",
        context_window=10_000,
        provider="synthetic",
    )
    signed_reasoning = {
        "type": "reasoning",
        "id": "rs-claude",
        "content": [{"type": "reasoning_text", "text": "Earlier reasoning"}],
        "encrypted_content": "synthetic-signature",
        "provider_data": {
            "model": config.model_name,
            "thinking_blocks": [{
                "type": "thinking", "thinking": "Earlier reasoning",
                "signature": "synthetic-signature",
            }],
        },
        "cost": 100,
    }
    latest = user("Latest request")
    answer = {"role": "assistant", "content": "I will inspect it", "cost": 100}
    latest_tool = tool("latest")
    history = [user("Old scope"), *tool("older"), *tool("old"), latest, signed_reasoning, answer, *latest_tool]
    original = copy.deepcopy(history)
    monkeypatch.setattr(
        strategy, "call_llm_to_compact", AsyncMock(return_value="<context>Older work</context>"),
    )

    result = await strategy.compact(
        config, history, counting_info=TokenCountingInfo(config.model_name, "chat"),
    )

    assert result.compacted
    assert not any(item.get("type") == "reasoning" for item in result.messages)
    assert all(item in result.messages for item in [latest, answer, *latest_tool])
    assert history == original


@pytest.mark.parametrize("completed", [1, 3])
def test_required_parallel_group_over_hard_budget_is_not_partially_retained(strategy, completed):
    group = [
        {"type": "function_call", "call_id": identity, "cost": 1_000}
        for identity in ("a", "b", "c")
    ] + [
        {"type": "function_call_output", "call_id": identity, "output": identity, "cost": 1_000}
        for identity in ("a", "b", "c")[:completed]
    ]
    history = [user("Old scope"), user("Latest request"), *group]
    original = copy.deepcopy(history)
    with pytest.raises(CompactionError, match="retention hard budget"):
        strategy.select_recent_history(history, CONFIG, fixed_overhead_tokens=6_000)
    assert history == original


def test_required_group_may_exceed_soft_target_but_not_hard_limit(strategy):
    history = [user("Old"), user("Latest", 1_000), *tool("latest", 1_000)]
    kept, _ = strategy.select_recent_history(history, CONFIG)
    assert kept == history[1:]
    with pytest.raises(CompactionError, match="hard budget"):
        strategy.select_recent_history(history, CONFIG, fixed_overhead_tokens=7_000)


def test_runtime_reminder_does_not_replace_latest_human_request(strategy):
    history = [user("Old"), user("Actual request"), *tool("latest")]
    history.append(user("<system-reminder>Current state</system-reminder>", 400))
    kept, _ = strategy.select_recent_history(history, CONFIG)
    assert history[1] in kept


def test_provenance_not_context_text_controls_replacement(strategy):
    generated = strategy.create_compressed_message_history("<context>Old task</context>", [{"role": "user", "content": "new"}])[:2]
    quoted = user("<context>Old task</context>")
    history = [*generated, quoted, *tool("latest")]
    kept, replaced = strategy.select_recent_history(history, CONFIG)
    assert generated[0] in replaced and generated[1] in replaced
    assert quoted in kept
    assert all(strategy.checkpoint_kind(item) is None for item in kept)


@pytest.mark.parametrize("retained", [
    [],
    [user("Retained request"), *tool("last")],
    [user("Retained request"), user("<system-reminder>Runtime notice</system-reminder>"),
     user("Retained correction"), *tool("last")],
])
def test_checkpoint_records_retained_requests_without_counting_runtime_notices(strategy, retained):
    checkpoint = strategy.create_compressed_message_history("Synthetic checkpoint", retained)[0]
    marker = checkpoint["provider_data"]["siada_compaction"]
    expected = sum(item.get("role") == "user" and not item["content"].startswith("<system-reminder>") for item in retained)
    assert marker["retained_request_count"] == expected
    assert json.loads(json.dumps(checkpoint))["provider_data"]["siada_compaction"] == marker


@pytest.mark.asyncio
async def test_multiple_confirmed_checkpoints_are_rolled_into_one(strategy, monkeypatch):
    from siada.agent_hub.context_filter import compaction_strategy as shared
    from tests.agent_hub.context_filter.test_compaction_task_continuity import _response, _count_tokens

    monkeypatch.setattr(shared, "calculate_tokens", _count_tokens)
    from siada.provider.token_counting import TokenCountingInfo
    monkeypatch.setattr(shared, "token_counting_info_from_config", lambda config, **kw: TokenCountingInfo(config.model_name, "chat"))
    client = AsyncMock(return_value=_response("<context>Updated task</context>"))
    monkeypatch.setattr(shared, "one_shot_completion", client)
    tail = [{"role": "user", "content": "tail"}]
    old = strategy.create_compressed_message_history("<context>Earlier constraints</context>", tail)[:2]
    old += strategy.create_compressed_message_history("<context>Later corrections</context>", tail)[:2]
    history = old + [user("Latest scope"), *tool("latest")]
    original = copy.deepcopy(history)
    result = await strategy.compact(CONFIG, history)
    assert result.compacted
    assert sum(strategy.checkpoint_kind(item) == "checkpoint" for item in result.messages) == 1
    context = json.loads(client.await_args.args[0][-1]["content"].split("\n# Understanding Context\n")[1])
    assert context["previous_checkpoints"] == ["Earlier constraints", "Later corrections"]
    assert not any(strategy.checkpoint_kind(item) for item in client.await_args.args[0][:-1])
    assert history == original


@pytest.mark.asyncio
async def test_oversized_final_checkpoint_is_rejected_without_mutation(strategy, monkeypatch):
    history = [user("Old"), user("Latest"), *tool("latest")]
    strategy.recent_tokens = 1
    original = copy.deepcopy(history)
    monkeypatch.setattr(strategy, "call_llm_to_compact", AsyncMock(return_value="<context>large</context>"))
    monkeypatch.setattr(strategy, "_count_tokens", lambda items, config: 9_501 if any(strategy.checkpoint_kind(i) for i in items) else 100)
    with pytest.raises(CompactionError, match="request budget"):
        await strategy.compact(CONFIG, history)
    assert history == original


@pytest.mark.parametrize("name", [None, "header_summary", "turn_prune_summary"])
@pytest.mark.parametrize("prompt", ["generic", "gpt"])
@pytest.mark.parametrize("im", [False, True])
def test_im_semantics_follow_scenario_not_strategy(name, prompt, im):
    model_config = SimpleNamespace(model_name="gpt-4o" if prompt == "gpt" else "synthetic-model")
    context = SimpleNamespace(model_run_config=model_config, compaction_strategy_name=name, im_mode=im)
    strategy = get_compaction_strategy(context)
    assert ("# IM Request Continuity" in strategy._get_compaction_user_prompt()) is im
    assert strategy.recent_tokens is None
    assert ("CONTEXT CHECKPOINT COMPACTION" in strategy._get_compaction_user_prompt()) is (prompt == "gpt")


@pytest.mark.asyncio
async def test_admission_route_is_request_local_on_shared_strategy(monkeypatch):
    import asyncio
    from siada.provider.token_counting import TokenCountingInfo
    strategy = SummarizeWithHeaderCompaction(recent_tokens=1)
    seen = []
    entered = asyncio.Event()

    async def summarize(config, history, **kwargs):
        seen.append(config._compaction_counting_info)
        if len(seen) == 2:
            entered.set()
        await asyncio.wait_for(entered.wait(), timeout=1)
        return "<context>Updated</context>"

    monkeypatch.setattr(strategy, "call_llm_to_compact", summarize)
    monkeypatch.setattr(strategy, "_count_tokens", lambda items, config: len(items) * 100)
    config = SimpleNamespace(model_name="gpt-4o", context_window=10_000, provider="synthetic")
    infos = [TokenCountingInfo("chat-route", "chat"), TokenCountingInfo("native-route", "responses")]
    results = await asyncio.gather(*(strategy.compact(config, [user("Old"), user("Latest")], counting_info=info) for info in infos))
    assert all(result.compacted for result in results)
    assert seen == infos
    assert not hasattr(config, "_compaction_counting_info")
    assert not hasattr(strategy, "_compaction_counting_info")
    # Both protocols permit a useful reduction above target.
    monkeypatch.setattr(strategy, "_count_tokens", lambda items, config: 8_000)
    for result, info in zip(results, infos, strict=True):
        strategy.validate_compacted_request(result.messages, config, counting_info=info, original_request_tokens=9_000)
        with pytest.raises(CompactionError, match="without reducing"):
            strategy.validate_compacted_request(result.messages, config, counting_info=info, original_request_tokens=8_000)


@pytest.mark.asyncio
async def test_marked_checkpoint_survives_disk_reload_then_rolls_forward(baseline, monkeypatch):
    from siada.agent_hub.context_filter import compaction_strategy as shared
    from tests.agent_hub.context_filter.test_compaction_task_continuity import _response, _count_tokens
    from siada.provider.token_counting import TokenCountingInfo
    from siada.services.file_session import FileSession

    strategy = SummarizeWithHeaderCompaction(recent_tokens=1)
    monkeypatch.setattr(strategy, "_count_tokens", lambda items, config: len(items) * 100)
    monkeypatch.setattr(shared, "calculate_tokens", _count_tokens)
    monkeypatch.setattr(shared, "token_counting_info_from_config", lambda config, **kwargs: TokenCountingInfo(config.model_name))
    completion = AsyncMock(side_effect=[_response("<context>Original checkpoint</context>"), _response("<context>Next checkpoint</context>")])
    monkeypatch.setattr(shared, "one_shot_completion", completion)
    store = baseline.session().openai_session
    original = [{"role": "user", "content": "Original scope"}, {"role": "user", "content": "Latest correction"}, *tool("first")]
    await store.add_items(original)
    await store.migrate_legacy_context(allow_history_only=True)
    snapshot = await store.get_context_snapshot()
    first = await strategy.compact(CONFIG, snapshot["items"])
    await store.replace_context_items(first.messages, expected_version=snapshot["context_version"])
    reloaded = FileSession(session_id=store.session_id, sessions_dir=store.sessions_dir, project_root=store.project_root, model_name="gpt-4o")
    restored = await reloaded.get_context_snapshot()
    assert strategy.checkpoint_kind(restored["items"][0]) == "checkpoint"
    second = await strategy.compact(CONFIG, restored["items"] + tool("next"))
    await reloaded.replace_context_items(second.messages, expected_version=restored["context_version"])
    assert strategy.checkpoint_text((await store.get_context_snapshot())["items"][0]) == "<context>Next checkpoint</context>"
    assert _understanding_context(completion.await_args)["previous_checkpoints"] == ["Original checkpoint"]
    assert (await reloaded.get_history_items()) == original


def _understanding_context(call):
    return json.loads(call.args[0][-1]["content"].split("\n# Understanding Context\n")[1])
