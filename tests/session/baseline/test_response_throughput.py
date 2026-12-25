"""Offline completed-response accounting, transaction and lifecycle regressions."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from agents import Agent, RunConfig, Runner
from agents.decorators import function_tool
from agents.run import CallModelData, ModelInputData

from siada.agent_hub.hooks.agent_processors.context_track_processor import ContextTrackProcessor
from siada.services.effective_context_session import EffectiveContextSession
from siada.services.response_throughput import ResponseTimingSample, ThroughputTurn, begin_throughput_run, ttft_p90
from siada.services.session_runtime_state import (
    STATE_FILE, apply_state, capture_context, load_state, record_response, restore_response_usage, restore_state,
)
from siada.services.session_storage import write_json


@pytest.fixture(autouse=True)
def synthetic_counting(monkeypatch):
    monkeypatch.setattr("siada.agent_hub.context_filter.request_token_estimator.calculate_tokens",
                        lambda _, items, **kwargs: len(items))


def measured_response(baseline, identity, tokens, seconds, *, ttft_seconds=None, generation_seconds=None):
    return SimpleNamespace(
        usage=baseline.usage(120, tokens), response_id=identity,
        _siada_output_sample=ResponseTimingSample.from_observation(
            tokens, seconds, ttft_seconds, generation_seconds,
        ),
    )


def observed_session(baseline):
    session = baseline.session()
    session.siada_config.io.acp_enabled = True
    send = Mock()
    session.siada_config.io._send_lifecycle_event = send
    context = baseline.context(session)
    return session, context, send


def test_weights_committed_responses_across_runs_but_not_turns(baseline):
    session, context, send = observed_session(baseline)
    turn = ThroughputTurn()
    run = begin_throughput_run(context, turn)
    first = measured_response(baseline, "first", 100, 10.0, ttft_seconds=9.0)
    record_response(context, first)
    assert send.call_count == 1
    assert send.call_args.args[0]["tokens_per_second"] == 100
    assert send.call_args.args[0]["decode_seconds"] == 1.0
    record_response(context, first)
    record_response(context, measured_response(baseline, "no-timing", 50, None))
    run.finish()

    resumed_context = baseline.context(session)
    resumed = begin_throughput_run(resumed_context, turn)
    run.committed(("late", ResponseTimingSample(100, 2.0, 1.0)))
    record_response(resumed_context, first)
    assert send.call_count == 1
    record_response(resumed_context, measured_response(baseline, "second", 200, 5.5, ttft_seconds=1.5))
    assert send.call_count == 2
    assert send.call_args.args[0] == {
        "type": "token_speed", "scope": "turn", "session_id": session.session_id, "restored": False,
        "samples": 2, "output_tokens": 300, "decode_seconds": 5.0, "tokens_per_second": 60.0,
        "ttft_samples": 2, "ttft_p90_seconds": 9.0,
    }
    resumed.finish()

    begin_throughput_run(context)
    assert send.call_args.args[0]["tokens_per_second"] is None
    assert send.call_args.args[0]["ttft_p90_seconds"] == 9.0
    assert begin_throughput_run(resumed_context, turn) is None
    record_response(context, first)
    assert send.call_count == 3
    record_response(context, measured_response(baseline, "third", 80, 4.0, ttft_seconds=2.0))
    assert send.call_count == 4
    assert send.call_args.args[0]["samples"] == 1
    assert send.call_args.args[0]["tokens_per_second"] == 40
    assert session.state.ttft_samples == [9.0, 1.5, 2.0]


def test_sub_second_decode_window_uses_measured_duration(baseline):
    session, context, send = observed_session(baseline)
    run = begin_throughput_run(context)
    record_response(
        context,
        measured_response(baseline, "fast", 80, 1.2, ttft_seconds=1.0, generation_seconds=0.8),
    )
    run.finish()
    event = send.call_args.args[0]
    assert event["decode_seconds"] == pytest.approx(0.4)
    assert event["tokens_per_second"] == pytest.approx(200.0)
    assert event["ttft_p90_seconds"] == pytest.approx(1.0)
    assert session.state.throughput_turn.decode_seconds == event["decode_seconds"]


def test_generation_origin_can_precede_visible_output(baseline):
    session, context, send = observed_session(baseline)
    run = begin_throughput_run(context)
    record_response(
        context,
        measured_response(baseline, "reasoning", 1000, 10.0,
                          ttft_seconds=9.0, generation_seconds=1.0),
    )
    run.finish()
    event = send.call_args.args[0]
    # Reasoning tokens divide by the generation window, not the visible-output wait.
    assert event["decode_seconds"] == pytest.approx(9.0)
    assert event["tokens_per_second"] == pytest.approx(1000 / 9.0)
    assert event["ttft_p90_seconds"] == pytest.approx(9.0)


@pytest.mark.parametrize("count,expected", [(0, None), (1, 1), (2, 2), (9, 9), (10, 9), (11, 10), (20, 18)])
def test_ttft_p90_uses_nearest_rank_without_interpolation(count, expected):
    samples = list(range(count, 0, -1))
    before = list(samples)
    assert ttft_p90(samples) == expected
    assert samples == before


def test_ttft_updates_after_each_response_and_is_memory_only(baseline):
    session, context, send = observed_session(baseline)
    run = begin_throughput_run(context)
    for index in range(1, 11):
        response = measured_response(baseline, f"latency-{index}", 100, index + 1.0, ttft_seconds=float(index))
        record_response(context, response)
        record_response(context, response)
        assert len(session.state.ttft_samples) == index
        assert send.call_count == index
    run.finish()
    assert send.call_count == 10
    assert send.call_args.args[0]["ttft_p90_seconds"] == 9.0
    assert send.call_args.args[0]["ttft_samples"] == 10
    store = session.openai_session
    saved = load_state(store.session_folder, session.session_id)
    assert "ttft" not in (store.session_folder / "runtime_state.json").read_text()
    assert "ttft" not in str(capture_context(context))
    apply_state(context, saved)
    assert len(session.state.ttft_samples) == 10
    assert send.call_args.args[0]["ttft_p90_seconds"] == 9.0
    publications = send.call_count
    begin_throughput_run(context)
    record_response(context, measured_response(baseline, "latency-11", 100, 12.0, ttft_seconds=11.0))
    assert send.call_count == publications + 2
    assert send.call_args_list[-2].args[0]["tokens_per_second"] is None
    assert send.call_args.args[0]["ttft_p90_seconds"] == 10.0
    previous_turn = session.state.throughput_turn
    restore_response_usage(session, saved)
    assert session.state.throughput_turn is None
    assert begin_throughput_run(context, previous_turn) is None
    assert session.state.ttft_samples == []
    assert send.call_args.args[0]["ttft_samples"] == 0
    assert send.call_args.args[0]["ttft_p90_seconds"] is None
    assert send.call_args.args[0]["tokens_per_second"] is None


@pytest.mark.parametrize("invalid", [None, -1.0, float("nan"), float("inf"), True, "1.0", 2.5])
def test_missing_or_invalid_ttft_does_not_fall_back_to_request_throughput(baseline, invalid):
    session, context, send = observed_session(baseline)
    run = begin_throughput_run(context)
    record_response(context, measured_response(baseline, "invalid-ttft", 100, 2.0, ttft_seconds=invalid))
    run.finish()
    assert session.state.ttft_samples == []
    assert send.call_args.args[0]["tokens_per_second"] is None
    assert send.call_args.args[0]["ttft_p90_seconds"] is None


def test_zero_decode_interval_keeps_valid_ttft_but_not_speed(baseline):
    _, context, send = observed_session(baseline)
    begin_throughput_run(context)
    record_response(context, measured_response(baseline, "buffered", 100, 2.0, ttft_seconds=2.0))
    event = send.call_args.args[0]
    assert event["samples"] == 0
    assert event["tokens_per_second"] is None
    assert event["ttft_samples"] == 1
    assert event["ttft_p90_seconds"] == 2.0
    record_response(context, measured_response(baseline, "first", 100, 2.0, ttft_seconds=1.0))
    record_response(context, measured_response(baseline, "no-window", 100, 2.0))
    event = send.call_args.args[0]
    assert event["samples"] == 1
    assert event["output_tokens"] == 100
    assert event["tokens_per_second"] == 100
    assert event["ttft_samples"] == 2
    assert event["ttft_p90_seconds"] == 2.0


def test_ttft_isolated_between_sessions_and_allows_zero_latency(baseline):
    first, context, send = observed_session(baseline)
    run = begin_throughput_run(context)
    record_response(context, measured_response(baseline, "instant", 100, 2.0, ttft_seconds=0.0))
    run.finish()
    assert send.call_args.args[0]["ttft_p90_seconds"] == 0.0
    other = baseline.session("other-ttft-session")
    assert other.state.ttft_samples == []
    assert first.state.ttft_samples == [0.0]


def test_real_session_resume_does_not_load_source_timing(baseline):
    from tests.session.baseline.test_state_resume import load_and_restore

    source, context, send = observed_session(baseline)
    run = begin_throughput_run(context)
    record_response(context, measured_response(baseline, "source-response", 100, 2.0, ttft_seconds=1.5))
    run.finish()
    target = baseline.session("resume-target")
    target.state.ttft_samples = [9.0]
    load_and_restore(source, target)
    assert target.session_id == source.session_id
    assert target.state.ttft_samples == []
    assert target.state.throughput_turn is None
    assert target.state.usage.output_tokens == 100
    assert source.state.ttft_samples == [1.5]


@pytest.mark.parametrize("tokens,seconds", [(0, 1), (-1, 1), (30, 0), (30, -1), (30, None),
                                            (30, float("nan")), (30, float("inf")), (True, 1)])
def test_invalid_measurements_never_publish(baseline, tokens, seconds):
    session, context, send = observed_session(baseline)
    run = begin_throughput_run(context)
    response = measured_response(baseline, "invalid", 30, seconds)
    response._siada_output_sample = ResponseTimingSample.from_observation(tokens, seconds, None)
    record_response(context, response)
    run.finish()
    assert send.call_count == 0
    assert session.state.throughput_turn.samples == 0


@pytest.mark.parametrize("key,seconds_key", [("throughput", "decode_seconds"), ("request_throughput", "request_seconds")])
def test_old_aggregates_do_not_affect_live_speed_after_resume_or_rollback(baseline, key, seconds_key):
    session, context, send = observed_session(baseline)
    folder = session.openai_session.session_folder
    record_response(context, measured_response(baseline, "old", 996, 1.0))
    legacy = capture_context(context)
    legacy[key] = {
        "samples": 1, "output_tokens": 996, seconds_key: 1.0,
        "records": {"old": {"output_tokens": 996, seconds_key: 1.0}},
    }
    write_json(folder / STATE_FILE, legacy)

    loaded = load_state(folder, session.session_id)
    assert key not in loaded
    restore_response_usage(session, loaded)
    assert send.call_args.args[0]["tokens_per_second"] is None
    assert session.state.usage.output_tokens == 996
    assert loaded["usage_records"] == legacy["usage_records"]

    run = begin_throughput_run(context)
    record_response(context, measured_response(baseline, "new", 300, 10.0, ttft_seconds=9.0))
    run.finish()
    assert send.call_args.args[0]["tokens_per_second"] == 300
    assert send.call_args.args[0]["ttft_p90_seconds"] == 9.0
    assert send.call_args.args[0]["decode_seconds"] == 1.0

    restored = restore_state(folder, session.session_id, legacy)
    assert key not in restored
    assert set(restored["usage_records"]) == {"old", "new"}
    apply_state(context, restored)
    assert session.state.throughput_turn.output_tokens == 300
    assert session.state.ttft_samples == [9.0]


def test_compaction_preserves_live_speed_but_restart_clears_it(baseline):
    session, context, send = observed_session(baseline)
    store = session.openai_session
    snapshot = store.migrate_legacy_context_sync(allow_history_only=True)
    run = begin_throughput_run(context)
    record_response(context, measured_response(baseline, "before-compaction", 100, 2.0, ttft_seconds=1.5))
    run.finish()
    saved = load_state(store.session_folder, session.session_id)
    store.replace_context_items_sync(
        [{"role": "user", "content": "[synthetic compacted context]"}],
        expected_version=snapshot["context_version"],
    )
    assert load_state(store.session_folder, session.session_id)["usage_records"] == saved["usage_records"]
    assert "request_throughput" not in saved and "throughput" not in saved
    assert session.state.throughput_turn.decode_seconds == 0.5
    assert session.state.ttft_samples == [1.5]
    restarted = baseline.session()
    restore_response_usage(restarted, saved)
    assert restarted.state.throughput_turn is None
    assert restarted.state.ttft_samples == []
    next_context = baseline.context(restarted)
    next_run = begin_throughput_run(next_context)
    record_response(next_context, measured_response(baseline, "after-compaction", 300, 4.0, ttft_seconds=1.0))
    next_run.finish()
    assert restarted.state.throughput_turn.output_tokens == 300
    assert restarted.state.throughput_turn.decode_seconds == 3.0
    new_session = baseline.session("new-session")
    restore_response_usage(new_session, None)
    assert new_session.state.throughput_turn is None


def test_subagents_and_stale_runs_do_not_publish(baseline):
    session, context, send = observed_session(baseline)
    context.is_subagent = True
    assert begin_throughput_run(context) is None
    context.is_subagent = False
    run = begin_throughput_run(context)
    session.session_id = "different-session"
    run.committed(("late", ResponseTimingSample(100, 2.0, 1.0)))
    run.finish()
    assert send.call_count == 0


@pytest.mark.parametrize("is_subagent", [False, True])
def test_copied_auxiliary_context_does_not_inherit_main_accounting(baseline, is_subagent):
    session, context, send = observed_session(baseline)
    run = begin_throughput_run(context)
    record_response(context, measured_response(baseline, "main", 100, 2.0, ttft_seconds=1.0))
    auxiliary = context.model_copy(update={"is_subagent": is_subagent})
    record_response(auxiliary, measured_response(baseline, "auxiliary", 300, 3.0, ttft_seconds=5.0))
    run.finish()
    assert send.call_count == 1
    assert send.call_args.args[0]["output_tokens"] == 100
    assert session.state.ttft_samples == [1.0]
    assert session.state.timed_response_ids == {"main"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_real_runner_commits_only_streaming_measurements(baseline, monkeypatch, stream):
    session, context, send = observed_session(baseline)
    session.openai_session.migrate_legacy_context_sync(allow_history_only=True)
    usage = baseline.usage(120, 996)
    usage.output_tokens_details.reasoning_tokens = 950
    model = baseline.model(session, [[baseline.text("done")]], [usage])
    agent = Agent(name="speed-test", model=model, instructions="# Context", hooks=ContextTrackProcessor())
    bridge = EffectiveContextSession(session.openai_session)
    run = begin_throughput_run(context)
    config = bridge.configure_run(RunConfig(tracing_disabled=True), agent=agent)
    times = iter([0.0, 9.0, 10.0])
    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: next(times))
    if stream:
        result = Runner.run_streamed(agent, input="continue", context=context, session=bridge, run_config=config)
        result.run_loop_task.add_done_callback(run.finish)
        async for _ in result.stream_events():
            pass
        await asyncio.sleep(0)
        event = send.call_args.args[0]
        assert event["scope"] == "turn"
        assert event["output_tokens"] == 996
        assert event["decode_seconds"] == 1.0
        assert event["tokens_per_second"] == 996
        assert event["ttft_p90_seconds"] == 9.0
        assert event["ttft_samples"] == 1
        assert session.state.timed_response_ids == {result.raw_responses[0].response_id}
    else:
        await Runner.run(agent, input="continue", context=context, session=bridge, run_config=config)
        run.finish()
        assert send.call_count == 0


@pytest.mark.asyncio
async def test_real_streaming_runner_weights_speed_across_tool_steps(baseline, monkeypatch):
    session, context, send = observed_session(baseline)
    session.openai_session.migrate_legacy_context_sync(allow_history_only=True)

    @function_tool
    async def lookup() -> str:
        return "synthetic tool result"

    first_usage = baseline.usage(120, 100)
    first_usage.output_tokens_details.reasoning_tokens = 80
    model = baseline.model(session, [
        [baseline.text("Checking", "message-checking"), baseline.call("tool-1", "lookup", {})],
        [baseline.text("done")],
    ], [first_usage, baseline.usage(150, 200)])
    agent = Agent(name="speed-test", model=model, tools=[lookup], hooks=ContextTrackProcessor())
    bridge = EffectiveContextSession(session.openai_session)
    begin_throughput_run(context)
    config = bridge.configure_run(RunConfig(tracing_disabled=True), agent=agent)
    times = iter([0.0, 9.0, 10.0, 100.0, 101.0, 105.0])

    def clock() -> float:
        now = next(times)
        if now == 100.0:
            assert send.call_count == 1
            assert send.call_args.args[0]["tokens_per_second"] == 100
        return now

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", clock)
    result = Runner.run_streamed(agent, input="continue", context=context, session=bridge, run_config=config)
    async for _ in result.stream_events():
        pass
    assert result.final_output == "done"
    assert [call.args[0]["tokens_per_second"] for call in send.call_args_list] == [100, 60]
    event = send.call_args.args[0]
    assert (event["samples"], event["output_tokens"], event["decode_seconds"]) == (2, 300, 5.0)


async def staged_bridge(baseline, context, *, ttft_seconds=None):
    store = context.session.openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    bridge = EffectiveContextSession(store)
    config = bridge.configure_run(RunConfig(model=baseline.model(context.session, [])))
    await config.call_model_input_filter(CallModelData(
        model_data=ModelInputData(input=[], instructions=""), agent=Agent(name="test"), context=context,
    ))
    response = SimpleNamespace(
        usage=baseline.usage(120, 100), response_id="measured", to_input_items=lambda: [{"role": "assistant", "content": "done"}],
    )
    bridge.observe_response_timing("measured", 100, 2.0, ttft_seconds)
    await bridge.response_received(response)
    return bridge, response


@pytest.mark.asyncio
async def test_commit_failure_keeps_sample_unpublished_and_retry_deduplicates(baseline, monkeypatch):
    from siada.services import session_runtime_state as state

    session, context, send = observed_session(baseline)
    run = begin_throughput_run(context)
    bridge, response = await staged_bridge(baseline, context, ttft_seconds=1.25)
    writer = state.write_json
    monkeypatch.setattr(state, "write_json", Mock(side_effect=OSError("synthetic disk failure")))
    with pytest.raises(OSError, match="disk failure"):
        await bridge.add_items(response.to_input_items())
    assert session.state.throughput_turn.samples == 0
    assert session.state.ttft_samples == []
    assert send.call_count == 0
    assert bridge._pending_response is not None
    monkeypatch.setattr(state, "write_json", writer)
    await bridge.add_items(response.to_input_items())
    record_response(context, response)
    run.finish()
    assert send.call_count == 1
    assert session.state.throughput_turn.decode_seconds == 0.75
    assert session.state.ttft_samples == [1.25]
    assert send.call_args.args[0]["ttft_p90_seconds"] == 1.25


@pytest.mark.asyncio
async def test_old_bridge_cannot_charge_a_new_run_on_a_reused_context(baseline):
    session, context, send = observed_session(baseline)
    begin_throughput_run(context)
    bridge, response = await staged_bridge(baseline, context, ttft_seconds=0.5)
    newer = begin_throughput_run(context)
    await bridge.add_items(response.to_input_items())
    bridge.observe_response_timing("late", 100, 2.0)
    assert bridge._response_timing is None
    newer.finish()
    assert send.call_count == 0
    assert session.state.ttft_samples == []
    assert session.state.throughput_turn.samples == 0


@pytest.mark.asyncio
async def test_cancellation_joins_response_commit_before_publication(baseline, monkeypatch):
    from siada.services import session_runtime_state as state

    session, context, send = observed_session(baseline)
    run = begin_throughput_run(context)
    bridge, response = await staged_bridge(baseline, context, ttft_seconds=0.5)
    started, release = threading.Event(), threading.Event()
    original = state.record_response

    def delayed_commit(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(state, "record_response", delayed_commit)
    task = asyncio.create_task(bridge.add_items(response.to_input_items()))
    task.add_done_callback(run.finish)
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    assert send.call_count == 0
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert send.call_count == 1
    assert send.call_args.args[0]["tokens_per_second"] == pytest.approx(100 / 1.5)
    assert send.call_args.args[0]["ttft_p90_seconds"] == 0.5


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["success", "error", "cancel"])
async def test_siada_runner_publishes_before_task_end_and_rejects_late_samples(baseline, monkeypatch, ending):
    from unittest.mock import AsyncMock
    from siada.services.siada_runner import SiadaRunner

    session, context, send = observed_session(baseline)
    release = asyncio.Event()
    started = asyncio.Event()

    async def sdk_run():
        record_response(context, measured_response(baseline, "committed", 100, 2.0, ttft_seconds=0.5))
        started.set()
        await release.wait()
        if ending == "error":
            raise RuntimeError("synthetic run failure")

    async def streamed(*args, **kwargs):
        return SimpleNamespace(run_loop_task=asyncio.create_task(sdk_run()), is_complete=False)

    agent = SimpleNamespace(name="synthetic", run_streamed=streamed)
    monkeypatch.setattr(SiadaRunner, "get_agent", AsyncMock(return_value=agent))
    monkeypatch.setattr(SiadaRunner, "build_context", AsyncMock(return_value=(context, RunConfig(), session.openai_session)))
    monkeypatch.setattr("siada.services.siada_runner.create_detailed_logger", lambda **kwargs: None)
    result = await SiadaRunner.run_agent("synthetic", "continue", session=session, stream=True)
    await started.wait()
    assert send.call_count == 1
    run = session.state.throughput_run
    assert run.is_current()
    if ending == "cancel":
        result.run_loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await result.run_loop_task
    else:
        release.set()
        if ending == "error":
            with pytest.raises(RuntimeError, match="run failure"):
                await result.run_loop_task
        else:
            await result.run_loop_task
    await asyncio.sleep(0)
    assert not run.is_current()
    run.committed(("late", ResponseTimingSample(100, 2.0, 0.5)))
    assert send.call_count == 1
    assert send.call_args.args[0]["tokens_per_second"] == pytest.approx(100 / 1.5)
    assert send.call_args.args[0]["ttft_p90_seconds"] == 0.5