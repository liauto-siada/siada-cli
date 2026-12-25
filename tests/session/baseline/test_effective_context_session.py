"""Real offline Runner coverage for identity-aware effective-context admission."""

import asyncio
import copy
import threading
from unittest.mock import Mock

import pytest
from agents import Agent, ModelSettings, RunConfig, Runner, function_tool
from agents.models.default_models import get_default_model_settings
from agents.run_internal.turn_preparation import get_model, get_model_settings

from siada.services.effective_context_session import EffectiveContextSession
from siada.provider.token_counting import token_counting_info_from_model
from siada.services.file_session import FileSession
from siada.services.session_storage import ContextVersionConflict, SessionStorageError


async def run_bridge(baseline, session, model, *, stream=False, input="continue",
                     admission_id=None, tools=None, config=None, context=None, hooks=None, agent_hooks=None, bridge=None):
    bridge = bridge or EffectiveContextSession(session.openai_session, admission_id=admission_id)
    context = context or baseline.context(session)
    agent = Agent(name="baseline-agent", model=model, instructions="# Context", tools=tools or [], hooks=agent_hooks)
    run_config = bridge.configure_run(config or RunConfig(tracing_disabled=True), agent=agent)
    kwargs = dict(input=input, context=context, session=bridge, run_config=run_config, max_turns=8, hooks=hooks)
    if stream:
        result = Runner.run_streamed(agent, **kwargs)
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(agent, **kwargs)
    return result


@pytest.mark.asyncio
async def test_auto_compaction_commit_publishes_context_usage(baseline, monkeypatch):
    baseline.compact_at = 1
    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    publish_usage = Mock()
    monkeypatch.setattr(
        "siada.support.context_usage.publish_context_usage", publish_usage,
    )
    count_locally = lambda _, value, **kwargs: len(value)
    monkeypatch.setattr(
        "siada.agent_hub.context_filter.request_token_estimator.calculate_tokens", count_locally,
    )
    monkeypatch.setattr(
        "siada.agent_hub.context_filter.compaction_strategy.calculate_tokens", count_locally,
    )
    model = baseline.model(session, [[baseline.text("done")]])

    await run_bridge(baseline, session, model, context=context)

    publish_usage.assert_called_once()
    assert publish_usage.call_args.args[0] is context
    assert any(
        item.get("content") == "[baseline compaction summary]"
        for item in publish_usage.call_args.args[1]
    )
    assert publish_usage.call_args.kwargs["instructions"] == "# Context"


@pytest.mark.parametrize("model_name", ["gpt-5.4", "gpt-6", "glm-test", None])
def test_metadata_without_early_resolution_preserves_sdk_implicit_settings(baseline, model_name):
    from types import SimpleNamespace
    from unittest.mock import Mock

    session = baseline.session()
    model = baseline.model(session, [])
    provider = SimpleNamespace(
        get_model=Mock(return_value=model), get_token_counting_info=lambda name: token_counting_info_from_model(model),
    )
    agent = Agent(name="synthetic", model=model_name)
    config = RunConfig(tracing_disabled=True, model_provider=provider)
    bridge = EffectiveContextSession(session.openai_session)
    configured = bridge.configure_run(config, agent=agent)
    assert bridge.token_counting_info == token_counting_info_from_model(model)
    provider.get_model.assert_not_called()
    assert configured.model == model_name
    assert get_model(agent, configured).wrapped_model is model
    expected = get_default_model_settings(model_name) if model_name else get_default_model_settings()
    assert get_model_settings(agent, configured) == expected
    assert configured.model_settings is None
    assert config.model is None and config.model_settings is None


def test_metadata_does_not_promote_agent_settings_to_run_overrides(baseline):
    from types import SimpleNamespace
    from unittest.mock import Mock

    session = baseline.session()
    model = baseline.model(session, [])
    provider = SimpleNamespace(
        get_model=Mock(return_value=model), get_token_counting_info=lambda name: token_counting_info_from_model(model),
    )
    agent = Agent(name="first", model="glm-test", model_settings=ModelSettings(temperature=0.3))
    config = RunConfig(tracing_disabled=True, model_provider=provider, model_settings=ModelSettings(max_tokens=1200))
    configured = EffectiveContextSession(session.openai_session).configure_run(config, agent=agent)
    provider.get_model.assert_not_called()
    other = Agent(name="second", model="glm-test", model_settings=ModelSettings(temperature=0.8))
    assert configured.model == "glm-test"
    assert configured.model_settings is config.model_settings
    assert get_model_settings(agent, configured).temperature == 0.3
    assert get_model_settings(other, configured).temperature == 0.8
    assert get_model_settings(other, configured).max_tokens == 1200
    assert get_model(agent, configured).wrapped_model is model
    assert get_model(other, configured).wrapped_model is model
    assert provider.get_model.call_count == 2
    assert all(call.args == ("glm-test",) for call in provider.get_model.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_steering_during_tool_loop_is_durable_and_seen_once(baseline, stream):
    from siada.services.steering import SteeringQueue, current_steering

    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    queue = SteeringQueue(session.session_id)

    @function_tool
    def wait_for_correction() -> str:
        """Simulate user input arriving while a tool is running."""
        queue.append("use the new direction", "steer-test")
        return "tool finished"

    model = baseline.model(session, [
        [baseline.call("steering-tool", "wait_for_correction", {})],
        [baseline.text("adjusted answer")],
    ])
    token = current_steering.set(queue)
    try:
        await run_bridge(baseline, session, model, stream=stream, tools=[wait_for_correction])
    finally:
        current_steering.reset(token)
    item = {"role": "user", "content": "<user_input>use the new direction</user_input>"}
    assert item not in model.requests[0]["input"]
    assert model.requests[1]["input"].count(item) == 1
    assert (await session.openai_session.get_history_items()).count(item) == 1
    assert not queue.pending
    queue.append("use the new direction", "steer-test")
    assert not queue.pending


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("outcome", ["completed", "interrupted", "early_write_failed"])
async def test_assistant_message_is_replayable_while_tool_runs(baseline, monkeypatch, stream, outcome):
    from siada.agent_hub.hooks.agent_processors.context_track_processor import ContextTrackProcessor
    from siada.services.agent_turn_runner import AgentTurnRunner
    from siada.support.message_classifier import format_native_items_for_display
    from test_siada_runner_display import ReplayAgent

    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    bridge = EffectiveContextSession(store)
    tool_started, tool_release = asyncio.Event(), asyncio.Event()
    write_started, write_release = threading.Event(), threading.Event()
    closing = asyncio.Event()
    message_text = "I will check the result."
    final_text = "The check is complete."

    persist = store.stage_assistant_messages_sync

    def gated_persist(*args, **kwargs):
        write_started.set()
        assert write_release.wait(10)
        if outcome == "early_write_failed":
            raise OSError("synthetic early UI write failure")
        persist(*args, **kwargs)

    flush = bridge.flush_ui_history

    async def observe_flush():
        if write_started.is_set() and not write_release.is_set():
            closing.set()
        await flush()

    monkeypatch.setattr(store, "stage_assistant_messages_sync", gated_persist)
    monkeypatch.setattr(bridge, "flush_ui_history", observe_flush)

    @function_tool
    async def check_result() -> str:
        """Wait until the test finishes reading the session from disk."""
        tool_started.set()
        await tool_release.wait()
        return "checked"

    model = baseline.model(session, [
        [baseline.text(message_text, "before-tool"), baseline.call("check-call", "check_result", {})],
        [baseline.text(final_text)],
    ])
    agent = ReplayAgent(name="baseline-agent", model=model, tools=[check_result], hooks=ContextTrackProcessor())
    config = RunConfig(tracing_disabled=True)
    context = baseline.context(session)
    kwargs = dict(user_input="Check the result", context=context, openai_session=store, run_config=config)

    async def configure(storage, run_config, *, agent):
        assert storage is store
        return bridge, bridge.configure_run(run_config, agent=agent)

    monkeypatch.setattr("siada.services.effective_context_session.configure_effective_run", configure)

    async def start():
        return await agent.run_streamed(**kwargs)

    async def consume(result):
        async for _ in result.stream_events():
            pass

    async def run():
        if stream:
            await AgentTurnRunner.run(start, consume)
        else:
            await agent.run(**kwargs)

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(tool_started.wait(), 5)
        assert await asyncio.to_thread(write_started.wait, 5)
        reopened = FileSession.from_file(store.history_file)

        def replayed_assistant_text():
            return [
                message["content"]
                for message in format_native_items_for_display(reopened.get_history_items_sync())
                if message["role"] == "assistant" and not message.get("subtype")
            ]

        assert replayed_assistant_text() == []
        assert not any(item.get("role") == "assistant" for item in await reopened.get_items())
        if outcome == "interrupted":
            task.cancel()
            await asyncio.wait_for(closing.wait(), 5)
            assert not task.done()
            write_release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            assert replayed_assistant_text() == [message_text]
            resumed_model = baseline.model(session, [[baseline.text(final_text)]])
            await run_bridge(
                baseline, session, resumed_model, stream=stream, agent_hooks=ContextTrackProcessor(),
            )
            assert not any(item.get("role") == "assistant" for item in resumed_model.requests[0]["input"])
        else:
            write_release.set()
            await bridge.flush_ui_history()
            assert replayed_assistant_text() == ([] if outcome == "early_write_failed" else [message_text])
            tool_release.set()
            await asyncio.wait_for(task, 5)
            assert [item.get("type") for item in model.requests[1]["input"]][-3:] == [
                "message", "function_call", "function_call_output",
            ]
        assert replayed_assistant_text() == [message_text, final_text]
    finally:
        write_release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def test_staged_assistant_message_survives_failed_commit_and_retry(baseline, monkeypatch):
    store = baseline.session().openai_session
    store.migrate_legacy_context_sync(allow_history_only=True)
    messages = [{"role": "assistant", "content": "Already shown"}]
    identity = "turn:request:0"
    for _ in range(2):
        store.stage_assistant_messages_sync(messages, request_identity=identity, expected_restore_generation=0)
    staged = store.get_history_items_sync()
    assert [item["content"] for item in staged] == ["Already shown"]

    commit = dict(message_ids=["turn:output:1"], ui_response_identity=identity)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_update_metadata", Mock(side_effect=OSError("synthetic metadata failure")))
        with pytest.raises(OSError, match="synthetic metadata failure"):
            store.append_context_items_sync(messages, **commit)
    assert store.get_history_items_sync() == staged
    assert store.get_context_snapshot_sync()["items"] == []

    assert store.append_context_items_sync(messages, **commit) == messages
    assert store.append_context_items_sync(messages, **commit) == []
    assert store.get_context_snapshot_sync()["items"] == store.get_history_items_sync() == messages


@pytest.mark.asyncio
async def test_identified_append_survives_compaction_and_cross_instance_retry(baseline):
    store = baseline.session().openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    items = [{"role": "user", "content": "continue"}]
    observed = []

    async def notify(items):
        observed.append(items)

    store.on_items_added = notify
    assert await store.append_context_items(items, message_ids=["turn-1"]) == items
    assert await store.replace_context_items([], expected_version=1) == 2
    second = FileSession.from_file(store.history_file)
    assert await second.append_context_items(items, message_ids=["turn-1"]) == []
    assert await store.get_context_items() == []
    assert await store.append_context_items(items, message_ids=["turn-2"]) == items
    assert await store.get_history_items() == items + items
    assert observed == [items, items]
    assert store.native_item_count == 2
    with pytest.raises(SessionStorageError, match="different content"):
        await store.append_context_items([{"role": "user", "content": "changed"}], message_ids=["turn-1"])
    assert await store.get_context_items() == items


@pytest.mark.asyncio
async def test_identified_append_rolls_back_both_views_and_receipt(baseline, monkeypatch):
    store = baseline.session().openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    before = {path.name: path.read_bytes() for path in store.session_folder.glob("*.json")}
    update = store._update_metadata

    def fail(*args):
        raise OSError("synthetic metadata failure")

    monkeypatch.setattr(store, "_update_metadata", fail)
    items = [{"role": "user", "content": "admitted"}]
    with pytest.raises(OSError):
        await store.append_context_items(items, message_ids=["turn-1"])
    assert before == {path.name: path.read_bytes() for path in store.session_folder.glob("*.json")}
    monkeypatch.setattr(store, "_update_metadata", update)
    assert await store.append_context_items(items, message_ids=["turn-1"]) == items


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("auto_compact", [False, True])
async def test_real_runner_distinct_identical_turns_are_not_content_deduplicated(baseline, stream, auto_compact):
    session = baseline.session()
    session.siada_config.auto_compact = auto_compact
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    model = baseline.model(session, [[baseline.text("first")], [baseline.text("second")]])
    for index in range(2):
        await run_bridge(baseline, session, model, stream=stream, admission_id=f"turn-{index}")
    items = await session.openai_session.get_context_items()
    assert len(items) == 4
    assert items == await session.openai_session.get_history_items()
    assert items.count({"role": "user", "content": "continue"}) == 2
    assert model.requests[1]["input"] == items[:-1]
    assert not any(key.startswith("_siada") for item in items for key in item)
    assert await session.openai_session.get_api_messages() == (None, -1)
    assert session.task_message_state.get_messages() == []
    assert session.task_message_state.get_real_messages() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_real_runner_mid_tool_compaction_cannot_replay_sdk_old_input(baseline, stream):
    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    baseline.compact_at = 5

    @function_tool
    def echo(value: str) -> str:
        """Return a deterministic tool output."""
        return value

    model = baseline.model(session, [
        [baseline.call("call-1", "echo", {"value": "one"})],
        [baseline.call("call-2", "echo", {"value": "two"})],
        [baseline.call("call-3", "echo", {"value": "three"})],
        [baseline.text("final")],
        [baseline.text("next")],
    ])
    await run_bridge(baseline, session, model, stream=stream, tools=[echo])
    assert [len(baseline.conversation_items(request["input"])) for request in model.requests] == [1, 3, 1, 3]
    assert model.requests[3]["input"][0]["content"] == "[baseline compaction summary]"
    assert not any(item.get("call_id") in {"call-1", "call-2"} for item in model.requests[3]["input"])
    history = await session.openai_session.get_history_items()
    assert len(history) == 8
    assert len(baseline.conversation_items(await session.openai_session.get_context_items())) == 4
    await run_bridge(baseline, session, model, stream=stream, input="next turn")
    assert len(await session.openai_session.get_history_items()) == 10
    assert not any(item.get("content") == "continue" for item in model.requests[4]["input"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_real_runner_failure_retry_reuses_explicit_admission_identity(baseline, stream):
    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    model = baseline.model(session, [RuntimeError("synthetic model failure"), [baseline.text("recovered")]])
    with pytest.raises(RuntimeError):
        await run_bridge(baseline, session, model, stream=stream, admission_id="logical-turn")
    assert await session.openai_session.get_context_items() == [{"role": "user", "content": "continue"}]
    await run_bridge(baseline, session, model, stream=stream, admission_id="logical-turn")
    assert len(await session.openai_session.get_context_items()) == 2
    assert len(await session.openai_session.get_history_items()) == 2
    assert model.requests[1]["input"] == [{"role": "user", "content": "continue"}]


@pytest.mark.asyncio
async def test_compaction_conflict_aborts_before_model_instead_of_overwriting(baseline):
    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)

    async def conflict(data):
        await store.append_context_items([{"role": "user", "content": "arrived"}], message_ids=["concurrent"])
        data.model_data.input = []
        return data.model_data

    model = baseline.model(session, [[baseline.text("must not run")]])
    with pytest.raises(ContextVersionConflict):
        await run_bridge(baseline, session, model, config=RunConfig(tracing_disabled=True, call_model_input_filter=conflict))
    assert model.requests == []
    assert [item["content"] for item in await store.get_context_items()] == ["continue", "arrived"]


@pytest.mark.asyncio
async def test_prepared_append_keeps_bridge_usable_without_rebuilding_ui_history(baseline):
    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    await session.openai_session.add_items([{"role": "user", "content": "legacy"}])
    model = baseline.model(session, [[baseline.text("answer")]])
    await run_bridge(baseline, session, model)
    assert model.requests[0]["input"] == [
        {"role": "user", "content": "legacy"}, {"role": "user", "content": "continue"},
    ]


@pytest.mark.asyncio
async def test_bridge_preserves_custom_run_config_and_detaches_filter_input(baseline):
    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    received = []

    async def custom(data):
        received.append(copy.deepcopy(data.model_data.input))
        return data.model_data

    config = RunConfig(tracing_disabled=True, workflow_name="custom", call_model_input_filter=custom)
    model = baseline.model(session, [[baseline.text("answer")]])
    await run_bridge(baseline, session, model, config=config)
    assert config.call_model_input_filter is custom
    assert config.session_input_callback is None
    assert received == [[{"role": "user", "content": "continue"}]]
    bridge = EffectiveContextSession(store)
    with pytest.raises(ValueError, match="owns"):
        bridge.configure_run(RunConfig(session_input_callback=lambda history, new: history + new))


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_post_filter_notifications_are_durable_before_failed_model_and_retry(baseline, stream):
    from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks

    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    context.hook_pending_contexts = ["[synthetic background completion]"]
    notice = {"role": "system", "content": context.hook_pending_contexts[0]}
    model = baseline.model(session, [RuntimeError("synthetic failure"), [baseline.text("retry")]])
    hooks = SiadaRunHooks(processors=[])
    with pytest.raises(RuntimeError):
        await run_bridge(baseline, session, model, stream=stream, hooks=hooks, context=context)
    assert context.hook_pending_contexts == []
    assert (await session.openai_session.get_context_items()).count(notice) == 1
    assert (await session.openai_session.get_history_items()).count(notice) == 1
    await run_bridge(baseline, session, model, stream=stream, hooks=hooks, context=context, input=[])
    assert model.requests[1]["input"].count(notice) == 1
    assert (await session.openai_session.get_history_items()).count(notice) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("agent_list_opened", [False, True])
@pytest.mark.parametrize("event", ["SessionStart", "PreTurn", "UserPromptSubmit"])
async def test_turn_hook_output_survives_prepare_model_failure_and_resume(
    baseline, monkeypatch, stream, resumed, agent_list_opened, event,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
    from siada.entrypoint.interaction.controller import Controller
    from siada.entrypoint.interaction.turn_policy import TurnPolicy
    from siada.foundation.code_agent_context import CodeAgentContext
    from siada.services.plugins.hook_runner import HookRunner
    from siada.services.plugins.types import HookEntry, HooksConfig, LoadedPlugin, PluginManifest
    from siada.services.session_runtime_state import empty_state, load_state
    from siada.services.siada_runner import SiadaRunner

    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    if resumed:
        session.state.pending_runtime_state = empty_state(session.session_id)
        session.state.pending_runtime_state["pending_notifications"] = ["restored notice"]
    if agent_list_opened:
        # The agent list can create a context before the first turn runs.
        agent = SimpleNamespace(name="synthetic")
        context = CodeAgentContext(root_dir=session.siada_config.workspace)
        monkeypatch.setattr(SiadaRunner, "_build_agent_context", AsyncMock(return_value=context))
        monkeypatch.setattr(SiadaRunner, "get_agent", AsyncMock(return_value=agent))
        loop = asyncio.get_running_loop()
        reply = loop.create_future()
        controller = SimpleNamespace(
            session=session, config=session.siada_config, _loop=loop,
            ui=SimpleNamespace(send_notification=lambda method, payload: reply.set_result((method, payload))),
        )
        Controller._handle_agent_control(controller, {
            "requestId": "list-before-first-turn", "rootId": session.session_id, "action": "list",
        })
        method, payload = await asyncio.wait_for(reply, timeout=2)
        assert method == "context/agentResponse"
        assert "result" in payload, payload
    else:
        context = baseline.context(session)
    runner = HookRunner(workspace=session.siada_config.workspace)
    runner.register_plugin_hooks(LoadedPlugin(
        name="synthetic", manifest=PluginManifest(name="synthetic"), path=".", source="test",
        hooks_config=HooksConfig(**{event: [HookEntry(command="printf 'synthetic turn time'")]}),
    ))
    policy = TurnPolicy(session.siada_config, SimpleNamespace(hook_runner=runner), lambda *args: None)
    responses = await runner.run_with_result(event)
    await policy._handle_hook_responses(responses, event, session)
    expected = ["restored notice", "synthetic turn time"] if resumed else ["synthetic turn time"]
    assert load_state(session.openai_session.session_folder, session.session_id)["pending_notifications"] == expected

    monkeypatch.setattr(SiadaRunner, "_prepare_checkpoint_with_timeout", AsyncMock())
    await SiadaRunner._prepare_context_for_run(context, session)
    assert context.hook_pending_contexts == expected
    session.state.agent_context = context
    model = baseline.model(session, [RuntimeError("synthetic model failure"), [baseline.text("retry")]])
    hooks = SiadaRunHooks(processors=[])
    with pytest.raises(RuntimeError, match="model failure"):
        await run_bridge(baseline, session, model, stream=stream, context=context, hooks=hooks)
    notice = {"role": "system", "content": "synthetic turn time"}
    assert model.requests[0]["input"].count(notice) == 1
    assert model.requests[0]["history"].count(notice) == 1
    assert context.hook_pending_contexts == []

    fresh_session = baseline.session()
    fresh_session.state.pending_runtime_state = load_state(fresh_session.openai_session.session_folder, fresh_session.session_id)
    fresh_context = baseline.context(fresh_session)
    await SiadaRunner._prepare_context_for_run(fresh_context, fresh_session)
    retry_model = baseline.model(fresh_session, [[baseline.text("resumed")]])
    await run_bridge(baseline, fresh_session, retry_model, stream=stream, context=fresh_context, hooks=hooks, input=[])
    assert retry_model.requests[0]["input"].count(notice) == 1
    assert (await fresh_session.openai_session.get_history_items()).count(notice) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True])
async def test_turn_hook_staging_failure_retains_queue_and_prevents_model(baseline, monkeypatch, live):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from siada.entrypoint.interaction.turn_policy import TurnPolicy
    from siada.services.plugins.types import HookResponse
    from siada.services.session_runtime_state import load_state

    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    if live:
        session.state.agent_context = baseline.context(session)
    runner = SimpleNamespace(set_workspace=lambda _: None, run_with_result=AsyncMock(
        side_effect=lambda event, *args: [HookResponse(additional_context="uncommitted notice")] if event == "PreTurn" else [],
    ))
    policy = TurnPolicy(session.siada_config, SimpleNamespace(hook_runner=runner), lambda *args: None)
    monkeypatch.setattr(policy, "_maybe_reset_goal_on_new_turn", lambda *args, **kwargs: None)
    monkeypatch.setattr("siada.io.stdin_interrupt_monitor.is_monitor_active", lambda: False)

    def fail_write(*args, **kwargs):
        raise OSError("synthetic hook storage failure")

    monkeypatch.setattr("siada.services.session_runtime_state.write_json", fail_write)
    turn = SimpleNamespace(execute=AsyncMock())
    with pytest.raises(OSError, match="storage failure"):
        await policy.execute(turn, "hello", session)
    turn.execute.assert_not_awaited()
    queued = (session.state.agent_context.hook_pending_contexts if live
              else session.state.pending_runtime_state["pending_notifications"])
    assert queued == ["uncommitted notice"]
    saved = load_state(session.openai_session.session_folder, session.session_id)
    assert saved is None or saved["pending_notifications"] == []


@pytest.mark.asyncio
async def test_cancelled_turn_hook_staging_finishes_before_ownership_release(baseline, monkeypatch):
    from siada.services.session_runtime_state import stage_session_notification_async, stage_session_notification, load_state

    session = baseline.session()
    entered = threading.Event()
    release = threading.Event()

    def delayed_stage(owner, text):
        entered.set()
        assert release.wait(5)
        stage_session_notification(owner, text)

    monkeypatch.setattr("siada.services.session_runtime_state.stage_session_notification", delayed_stage)
    task = asyncio.create_task(stage_session_notification_async(session, "cancelled staging notice"))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    saved = load_state(session.openai_session.session_folder, session.session_id)
    assert saved["pending_notifications"] == ["cancelled staging notice"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["exception", "cancel"])
@pytest.mark.parametrize("recover_pending", [False, True])
async def test_post_commit_callback_failure_keeps_admission_acknowledged(
    baseline, monkeypatch, stream, failure, recover_pending,
):
    from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
    from siada.services import session_runtime_state as state
    from siada.services.siada_runner import SiadaRunner
    from siada.support.resume_service import ResumeService

    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    notice = {"role": "system", "content": "synthetic committed notice"}
    later = {"role": "system", "content": "synthetic later notice"}
    context.hook_pending_contexts = [notice["content"]]
    state.save_context(context)
    bridge = EffectiveContextSession(store, admission_id="callback-retry")
    model = baseline.model(session, [[baseline.text("retry")], [baseline.text("resumed", "resumed")]])
    hooks = SiadaRunHooks(processors=[])

    async def run():
        return await run_bridge(baseline, session, model, stream=stream, context=context, hooks=hooks, bridge=bridge)

    if recover_pending:
        writer = state.write_json

        def fail_state(*args):
            raise OSError("synthetic state failure")

        monkeypatch.setattr(state, "write_json", fail_state)
        with pytest.raises(OSError, match="state failure"):
            await run()
        monkeypatch.setattr(state, "write_json", writer)

    started = asyncio.Event()
    stopped = asyncio.Event()

    async def after_commit(items):
        if notice not in items:
            return
        context.hook_pending_contexts.append(later["content"])
        started.set()
        try:
            if failure == "exception":
                raise RuntimeError("synthetic callback failure")
            await asyncio.Event().wait()
        finally:
            stopped.set()

    store.on_items_added = after_commit
    if failure == "cancel":
        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(stopped.wait(), 2)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    else:
        with pytest.raises(RuntimeError, match="callback failure"):
            await run()

    assert model.requests == []
    assert context.hook_pending_contexts == [later["content"]]
    assert bridge._pending_finalization is None
    assert bridge._request_input.count(notice) == 1
    assert bridge._request_version == (await store.get_context_snapshot())["context_version"]
    saved = state.load_state(store.session_folder, session.session_id)
    assert saved["pending_notifications"] == []
    assert saved["delivered_notifications"] == [state.notification_identity(notice["content"])]
    assert (await store.get_history_items()).count(notice) == 1
    assert (await store.get_context_items()).count(notice) == 1

    store.on_items_added = None
    await run()
    assert model.requests[0]["input"].count(notice) == 1
    assert model.requests[0]["input"].count(later) == 1
    assert context.hook_pending_contexts == []
    resume = ResumeService(session.siada_config.workspace)
    data = resume.session_manager.load_session(session.session_id, store.session_folder)
    fresh_session = baseline.session("resume-target")
    resume.restore_to_running_session(data, fresh_session)
    fresh_context = baseline.context(fresh_session)
    await SiadaRunner._prepare_context_for_run(fresh_context, fresh_session)
    assert len(fresh_context.hook_pending_contexts) == 1
    assert "[Session resume notice]" in fresh_context.hook_pending_contexts[0]
    await run_bridge(baseline, fresh_session, model, stream=stream, context=fresh_context, hooks=hooks, input=[])
    assert model.requests[1]["input"].count(notice) == 1
    assert model.requests[1]["input"].count(later) == 1
    assert (await fresh_session.openai_session.get_history_items()).count(notice) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("recover_pending", [False, True])
@pytest.mark.parametrize("fail_commit", [False, True])
async def test_cancellation_during_hook_commit_waits_for_outcome_before_retry(
    baseline, monkeypatch, stream, recover_pending, fail_commit,
):
    from agents import AgentHooks
    from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
    from siada.services import session_runtime_state as state

    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    notice = {"role": "system", "content": "synthetic notice cancelled during commit"}
    context.hook_pending_contexts = [notice["content"]]
    reminder_fields = (
        "pending_reminder_items", "pending_hallucination_reminder_items", "pending_repeated_tool_reminder_items",
    )
    reminders = [
        {"role": "user", "content": f"<system-reminder>synthetic cancelled {field}</system-reminder>"}
        for field in reminder_fields
    ]
    for field, reminder in zip(reminder_fields, reminders, strict=True):
        setattr(context, field, [copy.deepcopy(reminder)])
    state.save_context(context)
    bridge = EffectiveContextSession(store, admission_id="cancelled-commit")
    model = baseline.model(session, [[baseline.text("retry")]])
    hooks = SiadaRunHooks(processors=[])

    class ReminderHooks(AgentHooks):
        async def on_llm_start(self, context, agent, system_prompt, input_items):
            for field in reminder_fields:
                input_items.extend(copy.deepcopy(getattr(context.context, field)))

    async def run():
        return await run_bridge(
            baseline, session, model, stream=stream, context=context, hooks=hooks,
            agent_hooks=ReminderHooks(), bridge=bridge,
        )

    writer = state.write_json
    if recover_pending:
        def fail_state(*args):
            raise OSError("synthetic initial state failure")

        monkeypatch.setattr(state, "write_json", fail_state)
        with pytest.raises(OSError, match="initial state failure"):
            await run()

    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def paused_state_write(path, payload):
        writer(path, payload)
        loop.call_soon_threadsafe(started.set)
        if not release.wait(10):
            raise RuntimeError("synthetic commit wait timed out")
        if fail_commit:
            raise OSError("synthetic cancelled state failure")

    observed = []

    async def after_commit(items):
        if notice in items:
            observed.append(items)

    store.on_items_added = after_commit
    monkeypatch.setattr(state, "write_json", paused_state_write)
    admission_finished = asyncio.Event()
    admission_cancellations = []
    finalize = bridge.finalize_request_input

    async def observed_finalization(items):
        try:
            await finalize(items)
        except asyncio.CancelledError as error:
            admission_cancellations.append(error)
            raise
        finally:
            admission_finished.set()

    monkeypatch.setattr(bridge, "finalize_request_input", observed_finalization)
    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel("synthetic cancellation during commit")
        await asyncio.sleep(0)
        assert not task.done()
        assert model.requests == []
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        await asyncio.wait_for(admission_finished.wait(), 2)
    finally:
        release.set()
        await store.get_context_snapshot()
        monkeypatch.setattr(state, "write_json", writer)
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert model.requests == []
    assert observed == []
    saved = state.load_state(store.session_folder, session.session_id)
    assert bridge._request_version == (await store.get_context_snapshot())["context_version"]
    if fail_commit:
        assert isinstance(admission_cancellations[0].__cause__, OSError)
        assert bridge._pending_finalization[0] == [notice, *reminders]
        assert context.hook_pending_contexts == [notice["content"]]
        assert saved["pending_notifications"] == [notice["content"]]
        assert saved["delivered_notifications"] == []
        for field, reminder in zip(reminder_fields, reminders, strict=True):
            assert getattr(context, field) == [reminder]
            assert saved[field] == [reminder]
        assert await store.get_history_items() == [{"role": "user", "content": "continue"}]
    else:
        assert bridge._pending_finalization is None
        assert context.hook_pending_contexts == []
        assert saved["pending_notifications"] == []
        assert saved["delivered_notifications"] == [state.notification_identity(notice["content"])]
        assert bridge._request_input.count(notice) == 1
        for field in reminder_fields:
            assert getattr(context, field) == []
            assert saved[field] == []

    await run()
    assert model.requests[0]["input"].count(notice) == 1
    assert context.hook_pending_contexts == []
    for reminder in [notice, *reminders]:
        assert model.requests[0]["input"].count(reminder) == 1
        assert (await store.get_history_items()).count(reminder) == 1
    assert observed == ([[notice, *reminders]] if fail_commit else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_cancel", [False, True])
@pytest.mark.parametrize("include_notice", [False, True])
async def test_cancellation_after_durable_commit_before_worker_return_is_acknowledged(
    baseline, monkeypatch, repeat_cancel, include_notice,
):
    from agents.run import CallModelData, ModelInputData
    from siada.services import session_runtime_state as state

    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    notice = {"role": "system", "content": "synthetic durable notice before cancellation"}
    notices = [notice] if include_notice else []
    context.hook_pending_contexts = [notice["content"]] if include_notice else []
    context.todo_turns_since_write = 7
    state.save_context(context)
    bridge = EffectiveContextSession(store, admission_id="cancelled-worker-return")
    config = bridge.configure_run(RunConfig(model=baseline.model(session, [])))
    data = CallModelData(
        model_data=ModelInputData(input=[], instructions=""), agent=Agent(name="test"), context=context,
    )
    filtered = await config.call_model_input_filter(data)
    bridge.capture_pending_contexts(context.hook_pending_contexts)
    started = asyncio.Event()
    release = threading.Event()
    original_to_thread = asyncio.to_thread
    loop = asyncio.get_running_loop()

    async def paused_worker_return(function, *args, **kwargs):
        def committed_then_wait():
            result = function(*args, **kwargs)
            loop.call_soon_threadsafe(started.set)
            if not release.wait(10):
                raise RuntimeError("synthetic worker return timed out")
            return result

        return await original_to_thread(committed_then_wait)

    monkeypatch.setattr(asyncio, "to_thread", paused_worker_return)
    task = asyncio.create_task(bridge.finalize_request_input(filtered.input + notices))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel("synthetic first cancellation")
        await asyncio.sleep(0)
        assert not task.done()
        if repeat_cancel:
            task.cancel("synthetic repeated cancellation")
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError, match="first cancellation"):
            await asyncio.wait_for(task, 2)
    finally:
        release.set()
        await original_to_thread(store.get_context_snapshot_sync)
        monkeypatch.setattr(asyncio, "to_thread", original_to_thread)
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert bridge._pending_finalization is None
    assert bridge._request_commit_done is None
    assert context.hook_pending_contexts == []
    assert bridge._request_input.count(notice) == len(notices)
    assert bridge._request_version == (await store.get_context_snapshot())["context_version"]
    saved = state.load_state(store.session_folder, session.session_id)
    assert saved["pending_notifications"] == []
    assert saved["request_counters"]["cancelled-worker-return:request:0"]["todo_turns_since_write"] == 7
    await config.call_model_input_filter(data)
    assert await store.get_history_items() == notices


@pytest.mark.asyncio
@pytest.mark.parametrize("recover_pending", [False, True])
async def test_stream_cancelled_consumer_retry_waits_for_previous_commit(baseline, monkeypatch, recover_pending):
    from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
    from siada.services import session_runtime_state as state

    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    notice = {"role": "system", "content": "synthetic streamed notice cancelled before worker return"}
    context.hook_pending_contexts = [notice["content"]]
    state.save_context(context)
    bridge = EffectiveContextSession(store)
    model = baseline.model(session, [[baseline.text("retry")]])
    hooks = SiadaRunHooks(processors=[])

    async def run():
        return await run_bridge(baseline, session, model, stream=True, context=context, hooks=hooks, bridge=bridge)

    if recover_pending:
        writer = state.write_json

        def fail_state(*args):
            raise OSError("synthetic initial state failure")

        monkeypatch.setattr(state, "write_json", fail_state)
        with pytest.raises(OSError, match="initial state failure"):
            await run()
        monkeypatch.setattr(state, "write_json", writer)

    started = asyncio.Event()
    release = threading.Event()
    original_to_thread = asyncio.to_thread
    loop = asyncio.get_running_loop()

    async def paused_worker_return(function, *args, **kwargs):
        if function.__name__ != "commit":
            return await original_to_thread(function, *args, **kwargs)

        def committed_then_wait():
            result = function(*args, **kwargs)
            loop.call_soon_threadsafe(started.set)
            if not release.wait(10):
                raise RuntimeError("synthetic streamed worker return timed out")
            return result

        return await original_to_thread(committed_then_wait)

    monkeypatch.setattr(asyncio, "to_thread", paused_worker_return)
    task = asyncio.create_task(run())
    retry = None
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert bridge._request_commit_done is not None
        assert model.requests == []
        assert (await store.get_history_items()).count(notice) == 1
        assert state.load_state(store.session_folder, session.session_id)["pending_notifications"] == []
        monkeypatch.setattr(asyncio, "to_thread", original_to_thread)
        retry = asyncio.create_task(run())
        await asyncio.sleep(0)
        assert not retry.done()
        assert model.requests == []
        release.set()
        await asyncio.wait_for(retry, 2)
    finally:
        release.set()
        monkeypatch.setattr(asyncio, "to_thread", original_to_thread)
        for pending_task in (task, retry):
            if pending_task is not None:
                if not pending_task.done():
                    pending_task.cancel()
                await asyncio.gather(pending_task, return_exceptions=True)
        if bridge._request_commit_done is not None:
            await asyncio.wait_for(bridge._request_commit_done.wait(), 2)

    assert bridge._request_commit_done is None
    assert bridge._pending_finalization is None
    assert context.hook_pending_contexts == []
    assert model.requests[0]["input"].count(notice) == 1
    assert (await store.get_history_items()).count(notice) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_same_bridge_recovery_commits_runtime_state_before_filter_and_resume(baseline, monkeypatch, stream):
    from agents import AgentHooks
    from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
    from siada.services import session_runtime_state as state
    from siada.services.siada_runner import SiadaRunner
    from siada.support.resume_service import ResumeService

    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    notice = {"role": "system", "content": "synthetic recoverable notice"}
    context.hook_pending_contexts = [notice["content"]]
    context.todo_turns_since_write = 7
    context.todo_turns_since_reminder = 3
    reminder_fields = (
        "pending_reminder_items", "pending_hallucination_reminder_items", "pending_repeated_tool_reminder_items",
    )
    reminders = [
        {"role": "user", "content": f"<system-reminder>synthetic {field}</system-reminder>"}
        for field in reminder_fields
    ]
    for field, reminder in zip(reminder_fields, reminders, strict=True):
        setattr(context, field, [copy.deepcopy(reminder)])
    state.save_context(context)
    bridge = EffectiveContextSession(store, admission_id="state-retry")
    model = baseline.model(session, [[baseline.text("resumed")]])
    hooks = SiadaRunHooks(processors=[])
    interrupted = False

    async def filter_input(data):
        if interrupted:
            raise RuntimeError("synthetic interruption after recovery")
        return data.model_data

    class ReminderHooks(AgentHooks):
        async def on_llm_start(self, context, agent, system_prompt, input_items):
            for field in reminder_fields:
                input_items.extend(copy.deepcopy(getattr(context.context, field)))

    async def run():
        return await run_bridge(
            baseline, session, model, stream=stream, context=context, hooks=hooks, agent_hooks=ReminderHooks(),
            bridge=bridge, config=RunConfig(tracing_disabled=True, call_model_input_filter=filter_input),
        )

    writer = state.write_json

    def fail_state(*args):
        raise OSError("synthetic state failure")

    monkeypatch.setattr(state, "write_json", fail_state)
    with pytest.raises(OSError, match="state failure"):
        await run()
    before = store.get_checkpoint_snapshot_sync()
    pending = copy.deepcopy(bridge._pending_finalization)
    with pytest.raises(OSError, match="state failure"):
        await run()
    assert model.requests == []
    assert store.get_checkpoint_snapshot_sync() == before
    assert bridge._pending_finalization == pending
    assert context.hook_pending_contexts == [notice["content"]]
    for field, reminder in zip(reminder_fields, reminders, strict=True):
        assert getattr(context, field) == [reminder]

    monkeypatch.setattr(state, "write_json", writer)
    interrupted = True
    observed = []

    async def after_commit(items):
        observed.append(items)

    store.on_items_added = after_commit
    with pytest.raises(RuntimeError, match="interruption after recovery"):
        await run()
    assert model.requests == []
    assert observed == [[notice, *reminders]]
    assert bridge._pending_finalization is None
    assert context.hook_pending_contexts == []
    saved = state.load_state(store.session_folder, session.session_id)
    assert saved["pending_notifications"] == []
    assert saved["delivered_notifications"] == [state.notification_identity(notice["content"])]
    assert saved["request_counters"]["state-retry:request:0"] == {
        "todo_turns_since_write": 7, "todo_turns_since_reminder": 3,
    }
    for field in reminder_fields:
        assert getattr(context, field) == []
        assert saved[field] == []

    resume = ResumeService(session.siada_config.workspace)
    data = resume.session_manager.load_session(session.session_id, store.session_folder)
    fresh_session = baseline.session("resume-target")
    resume.restore_to_running_session(data, fresh_session)
    fresh_context = baseline.context(fresh_session)
    await SiadaRunner._prepare_context_for_run(fresh_context, fresh_session)
    assert len(fresh_context.hook_pending_contexts) == 1
    assert "[Session resume notice]" in fresh_context.hook_pending_contexts[0]
    assert fresh_context.todo_turns_since_write == 7
    await run_bridge(baseline, fresh_session, model, stream=stream, context=fresh_context, hooks=hooks, input=[])
    assert model.requests[0]["input"].count(notice) == 1
    assert (await fresh_session.openai_session.get_history_items()).count(notice) == 1
    for reminder in reminders:
        assert model.requests[0]["input"].count(reminder) == 1
        assert (await fresh_session.openai_session.get_history_items()).count(reminder) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_todo_post_filter_reminder_commits_once_and_usage_has_no_history_mirror(baseline, stream):
    from siada.agent_hub.hooks.agent_processors.context_track_processor import ContextTrackProcessor
    from siada.agent_hub.hooks.siada_agent_hooks import SiadaAgentHooks
    from siada.agent_hub.hooks.processors.todo_reminder_processor import (
        TodoReminderProcessor, TURNS_BETWEEN_REMINDERS_THRESHOLD, TURNS_SINCE_WRITE_THRESHOLD,
    )
    from siada.tools.todo.models import TodoItem
    from siada.tools.todo.todo_write_tool import todo_write

    session = baseline.session()
    store = session.openai_session
    history = [{"role": "user", "content": "original"}]
    for index in range(TURNS_SINCE_WRITE_THRESHOLD):
        history.append({"role": "user", "content": f"step {index}"})
        history.append(baseline.text(f"progress {index}", f"progress-{index}").model_dump(exclude_none=True))
    store.add_items_sync(history)
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    context.todos = [TodoItem(content="Add tests", active_form="Adding tests", status="in_progress")]
    context.todo_turns_since_reminder = TURNS_BETWEEN_REMINDERS_THRESHOLD
    model = baseline.model(session, [RuntimeError("synthetic failure"), [baseline.text("retry")]])
    hooks = SiadaAgentHooks(processors=[ContextTrackProcessor(), TodoReminderProcessor()])
    with pytest.raises(RuntimeError):
        await run_bridge(baseline, session, model, stream=stream, context=context, agent_hooks=hooks, tools=[todo_write])
    reminders = [item for item in model.requests[0]["input"] if "<system-reminder>" in str(item)]
    assert len(reminders) == 1
    assert (await store.get_history_items()).count(reminders[0]) == 1
    assert context.pending_reminder_items == []
    await run_bridge(baseline, session, model, stream=stream, context=context, agent_hooks=hooks, input=[], tools=[todo_write])
    assert model.requests[1]["input"].count(reminders[0]) == 1
    assert (await store.get_history_items()).count(reminders[0]) == 1
    assert session.task_message_state.get_messages() == []
    assert session.state.usage.total_tokens == 150


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("active_form_key", ["active_form", "activeForm"])
async def test_resumed_todos_reach_model_reminder_and_persist_once(baseline, stream, active_form_key):
    from siada.agent_hub.hooks.agent_processors.context_track_processor import ContextTrackProcessor
    from siada.agent_hub.hooks.siada_agent_hooks import SiadaAgentHooks
    from siada.agent_hub.hooks.processors.todo_reminder_processor import (
        TodoReminderProcessor, TURNS_BETWEEN_REMINDERS_THRESHOLD, TURNS_SINCE_WRITE_THRESHOLD,
    )
    from siada.services.session_runtime_state import load_state, save_context
    from siada.services.siada_runner import SiadaRunner
    from siada.support.resume_service import ResumeService
    from siada.tools.todo.models import TodoItem
    from siada.tools.todo.todo_write_tool import todo_write

    original = baseline.session("todo-original")
    await original.openai_session.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(original)
    hooks = SiadaAgentHooks(processors=[ContextTrackProcessor(), TodoReminderProcessor()])
    expected = [TodoItem(content="Add tests", active_form="Adding tests", status="in_progress")]
    model = baseline.model(original, [
        [baseline.call("todo-seed", "todo_write", {"todos": [{
            "content": expected[0].content, active_form_key: expected[0].active_form,
            "status": expected[0].status,
        }]})],
        [baseline.text("work started")],
    ])
    await run_bridge(
        baseline, original, model, stream=stream, context=context, agent_hooks=hooks, tools=[todo_write],
    )
    assert context.todos == expected

    progress = []
    for index in range(TURNS_SINCE_WRITE_THRESHOLD - 1):
        progress.append({"role": "user", "content": f"step {index}"})
        progress.append(baseline.text(f"progress {index}", f"progress-{index}").model_dump(exclude_none=True))
    await original.openai_session.add_items(progress)
    context.todo_turns_since_reminder = TURNS_BETWEEN_REMINDERS_THRESHOLD - 1
    save_context(context)

    resume = ResumeService(original.siada_config.workspace)
    data = resume.session_manager.load_session(original.session_id, original.openai_session.session_folder)
    fresh = baseline.session("todo-resume-target")
    resume.restore_to_running_session(data, fresh)
    restored = baseline.context(fresh)
    await SiadaRunner._prepare_context_for_run(restored, fresh)
    assert restored.todos == expected
    assert fresh.task_message_state.get_messages() == []

    resumed_model = baseline.model(fresh, [[baseline.text("continued")], [baseline.text("more progress")]])
    await run_bridge(
        baseline, fresh, resumed_model, stream=stream, context=restored, agent_hooks=hooks, tools=[todo_write],
    )
    reminders = [
        item for item in resumed_model.requests[0]["input"]
        if "existing contents of your todo list" in str(item.get("content", ""))
    ]
    assert len(reminders) == 1
    assert "[in_progress] Add tests" in reminders[0]["content"]
    assert (await fresh.openai_session.get_context_items()).count(reminders[0]) == 1
    assert (await fresh.openai_session.get_history_items()).count(reminders[0]) == 1
    assert restored.pending_reminder_items == []
    saved = load_state(fresh.openai_session.session_folder, fresh.session_id)
    assert saved["todos"] == [item.model_dump() for item in expected]
    assert saved["pending_reminder_items"] == []

    await SiadaRunner._prepare_context_for_run(restored, fresh)
    await run_bridge(
        baseline, fresh, resumed_model, stream=stream, context=restored, agent_hooks=hooks, tools=[todo_write],
    )
    assert resumed_model.requests[1]["input"].count(reminders[0]) == 1
    assert (await fresh.openai_session.get_history_items()).count(reminders[0]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_hook_storage_failure_retains_notice_and_prevents_model_call(baseline, monkeypatch, stream):
    from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks

    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    context.hook_pending_contexts = ["[do not lose]"]
    update = store._update_metadata

    def fail(items):
        if any(item.get("content") == "[do not lose]" for item in items):
            raise OSError("synthetic hook admission failure")
        update(items)

    monkeypatch.setattr(store, "_update_metadata", fail)
    model = baseline.model(session, [[baseline.text("retry")]])
    hooks = SiadaRunHooks(processors=[])
    with pytest.raises(OSError):
        await run_bridge(baseline, session, model, stream=stream, context=context, hooks=hooks)
    assert model.requests == []
    assert context.hook_pending_contexts == ["[do not lose]"]
    assert await store.get_context_items() == [{"role": "user", "content": "continue"}]
    monkeypatch.setattr(store, "_update_metadata", update)
    await run_bridge(baseline, session, model, stream=stream, context=context, hooks=hooks, input=[])
    assert context.hook_pending_contexts == []
    assert model.requests[0]["input"].count({"role": "system", "content": "[do not lose]"}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_queued_input_identity_and_commit_notification_survive_model_failure(baseline, monkeypatch, stream):
    from siada.io import stdin_interrupt_monitor as monitor

    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    pending = [("queue-1", "queued input", None)]
    events = []

    def drain():
        result = list(pending)
        pending.clear()
        return result

    monkeypatch.setattr(monitor, "drain_pending_injections", drain)
    monkeypatch.setattr(monitor, "_send_queue_notification", lambda *args: events.append(args))
    model = baseline.model(session, [RuntimeError("synthetic failure"), [baseline.text("retry")]])
    with pytest.raises(RuntimeError):
        await run_bridge(baseline, session, model, stream=stream)
    assert events == [("queue_item_consumed", {"id": "queue-1", "content": "queued input"})]
    queued = {"role": "user", "content": "<user_input>queued input</user_input>"}
    assert (await session.openai_session.get_context_items()).count(queued) == 1
    pending.append(("queue-1", "queued input", None))
    await run_bridge(baseline, session, model, stream=stream, input=[])
    assert model.requests[1]["input"].count(queued) == 1
    assert (await session.openai_session.get_history_items()).count(queued) == 1


@pytest.mark.asyncio
async def test_queue_storage_failure_restores_original_order_without_consume_ack(baseline, monkeypatch):
    from collections import deque
    from siada.io import stdin_interrupt_monitor as monitor

    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    queued = [("queue-1", "first queued", None), ("queue-2", "second queued", None)]
    monkeypatch.setattr(monitor, "_pending_injections", deque(queued))
    monkeypatch.setattr(monitor, "drain_pending_injections", lambda: [monitor._pending_injections.popleft() for _ in range(len(monitor._pending_injections))])
    events = []
    monkeypatch.setattr(monitor, "_send_queue_notification", lambda *args: events.append(args))
    update = store._update_metadata

    def fail(items):
        if any("queued" in str(item.get("content")) for item in items):
            monitor._pending_injections.append(("queue-3", "arrived later", None))
            raise OSError("synthetic queued admission failure")
        update(items)

    monkeypatch.setattr(store, "_update_metadata", fail)
    model = baseline.model(session, [[baseline.text("must not run")]])
    with pytest.raises(OSError):
        await run_bridge(baseline, session, model)
    assert model.requests == [] and events == []
    assert list(monitor._pending_injections) == queued + [("queue-3", "arrived later", None)]
    assert await store.get_history_items() == [{"role": "user", "content": "continue"}]


@pytest.mark.asyncio
async def test_final_hook_admission_retry_does_not_duplicate_already_committed_tail(baseline):
    from agents.run import CallModelData, ModelInputData

    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    bridge = EffectiveContextSession(session.openai_session)
    context = baseline.context(session)
    await bridge.session_input_callback([], [{"role": "user", "content": "continue"}])
    config = bridge.configure_run(RunConfig(model=baseline.model(session, [])))
    data = CallModelData(model_data=ModelInputData(input=[], instructions=""), agent=Agent(name="test"), context=context)
    filtered = await config.call_model_input_filter(data)
    filtered.input.append({"role": "system", "content": "notice"})
    await bridge.finalize_request_input(filtered.input)
    await bridge.finalize_request_input(filtered.input)
    assert (await session.openai_session.get_context_items()).count({"role": "system", "content": "notice"}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("kind", ["todo", "hallucination", "repeated_tool"])
async def test_uncommitted_processor_reminder_survives_storage_failure_and_retries(baseline, monkeypatch, stream, kind):
    from siada.agent_hub.hooks.processors.model_hallucination_suppression_processor import ModelHallucinationSuppressionProcessor
    from siada.agent_hub.hooks.processors.repeated_tool_reminder_processor import RepeatedToolReminderProcessor
    from siada.agent_hub.hooks.processors.todo_reminder_processor import TodoReminderProcessor
    from siada.agent_hub.hooks.siada_agent_hooks import SiadaAgentHooks

    field, processor = {
        "todo": ("pending_reminder_items", TodoReminderProcessor()),
        "hallucination": ("pending_hallucination_reminder_items", ModelHallucinationSuppressionProcessor()),
        "repeated_tool": ("pending_repeated_tool_reminder_items", RepeatedToolReminderProcessor()),
    }[kind]
    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    reminder = {"role": "user", "content": f"<system-reminder>uncommitted {kind}</system-reminder>"}
    setattr(context, field, [reminder])
    update = store._update_metadata

    def fail(items):
        if reminder in items:
            raise OSError("synthetic reminder storage failure")
        update(items)

    monkeypatch.setattr(store, "_update_metadata", fail)
    model = baseline.model(session, [[baseline.text("retry")]])
    hooks = SiadaAgentHooks(processors=[processor])
    with pytest.raises(OSError):
        await run_bridge(baseline, session, model, stream=stream, context=context, agent_hooks=hooks)
    assert model.requests == []
    assert getattr(context, field) == [reminder]
    monkeypatch.setattr(store, "_update_metadata", update)
    await run_bridge(baseline, session, model, stream=stream, context=context, agent_hooks=hooks, input=[])
    assert model.requests[0]["input"].count(reminder) == 1
    assert (await store.get_history_items()).count(reminder) == 1
    assert getattr(context, field) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_notice_arriving_after_filter_is_captured_but_later_notice_is_retained(baseline, stream):
    from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks

    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    notice = {"role": "system", "content": "arrived during filter"}

    async def add_notice(data):
        data.context.hook_pending_contexts.append(notice["content"])
        return data.model_data

    async def after_commit(items):
        if notice in items:
            context.hook_pending_contexts.append("arrived during admission")

    store.on_items_added = after_commit
    model = baseline.model(session, [[baseline.text("done")]])
    await run_bridge(
        baseline, session, model, stream=stream, context=context, hooks=SiadaRunHooks(processors=[]),
        config=RunConfig(tracing_disabled=True, call_model_input_filter=add_notice),
    )
    assert model.requests[0]["input"].count(notice) == 1
    assert context.hook_pending_contexts == ["arrived during admission"]
    assert (await store.get_history_items()).count(notice) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_post_filter_context_conflict_aborts_before_provider(baseline, stream):
    from agents import RunHooks

    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)

    class ConflictingHooks(RunHooks):
        async def on_llm_start(self, context, agent, system_prompt, input_items):
            snapshot = await store.get_context_snapshot()
            await store.replace_context_items([], expected_version=snapshot["context_version"])

    model = baseline.model(session, [[baseline.text("must not run")]])
    with pytest.raises(ContextVersionConflict):
        await run_bridge(baseline, session, model, stream=stream, hooks=ConflictingHooks())
    assert model.requests == []
    assert await store.get_context_items() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_caller_cancellation_preserves_admission_and_closes_model(baseline, monkeypatch, stream):
    session = baseline.session()
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    model = baseline.model(session, [])
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def waiting(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(model, "_next", waiting)
    task = asyncio.create_task(run_bridge(baseline, session, model, stream=stream))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(stopped.wait(), 2)
        assert await session.openai_session.get_context_items() == [{"role": "user", "content": "continue"}]
        assert await session.openai_session.get_history_items() == await session.openai_session.get_context_items()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
