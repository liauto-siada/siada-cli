"""Hook output routing, command failures and compatibility."""

import asyncio
import json
import shlex
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from siada.services.plugins.hook_runner import HookRunner
from siada.services.plugins.types import HookEntry, HookResponse, HooksConfig, LoadedPlugin, PluginManifest


def register(runner, event, entries):
    runner.register_plugin_hooks(LoadedPlugin(
        name="synthetic", manifest=PluginManifest(name="synthetic"),
        path=".", source="test", hooks_config=HooksConfig(**{event: entries}),
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["PreTurn", "UserPromptSubmit", "SessionStart", "PostTurn", "SessionEnd"])
async def test_plain_stdout_routes_by_event(event, tmp_path):
    runner = HookRunner(workspace=str(tmp_path))
    register(runner, event, [HookEntry(command="printf 'synthetic date output'")])
    response, = await runner.run_with_result(event)
    assert response.display_message == "synthetic date output"
    assert response.additional_context == (
        "synthetic date output" if event in ("PreTurn", "UserPromptSubmit", "SessionStart") else None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,ui,context", [
    ({"message": "UI only"}, "UI only", None),
    ({"additionalContext": "model", "message": ""}, "", "model"),
    ({"message": "UI", "additionalContext": "model"}, "UI", "model"),
    ({"additionalContext": "legacy"}, "legacy", "legacy"),
    ({"systemMessage": "hookify"}, "hookify", "hookify"),
    ({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "nested"}}, "nested", "nested"),
])
async def test_structured_output_keeps_channels_separate(payload, ui, context):
    runner = HookRunner()
    register(runner, "UserPromptSubmit", [HookEntry(command=f"printf %s {shlex.quote(json.dumps(payload))}")])
    response, = await runner.run_with_result("UserPromptSubmit")
    assert response.display_message == ui
    assert response.additional_context == context


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["continue", "stop"])
async def test_nonzero_exit_discards_stdout_and_honors_failure_policy(strategy, tmp_path):
    runner = HookRunner(workspace=str(tmp_path))
    register(runner, "PreTurn", [
        HookEntry(command="printf 'must not be injected'; exit 7", on_error=strategy),
        HookEntry(command="printf 'next hook'"),
    ])
    responses = await runner.run_with_result("PreTurn")
    assert responses[0].continue_ == (strategy == "continue")
    assert responses[0].additional_context is None
    assert "code 7" in responses[0].message
    assert len(responses) == (2 if strategy == "continue" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["continue", "stop"])
async def test_custom_timeout_and_cleanup(strategy, monkeypatch):
    proc = SimpleNamespace(pid=123456, returncode=None, communicate=AsyncMock(side_effect=asyncio.TimeoutError),
                           kill=Mock(), wait=AsyncMock())
    monkeypatch.setattr(asyncio, "create_subprocess_shell", AsyncMock(return_value=proc))
    monkeypatch.setattr("siada.services.plugins.hook_runner.os.killpg", Mock())
    wait_for = asyncio.wait_for
    timeouts = []

    async def observe(awaitable, timeout):
        timeouts.append(timeout)
        return await wait_for(awaitable, timeout)

    monkeypatch.setattr(asyncio, "wait_for", observe)
    response = await HookRunner()._execute_with_result(
        HookEntry(command="synthetic", timeout=0.25, on_error=strategy),
        "synthetic", ".", "PreTurn", "{}",
    )
    assert timeouts == [0.25]
    assert response.continue_ == (strategy == "continue")
    assert "0.25s" in response.message
    proc.wait.assert_awaited_once()


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "5"])
def test_invalid_timeout_is_rejected(timeout):
    with pytest.raises(ValueError, match="timeout"):
        HookEntry.from_dict({"command": "true", "timeout": timeout})


def test_async_stop_policy_is_rejected():
    with pytest.raises(ValueError, match="Async"):
        HookEntry.from_dict({"command": "true", "async": True, "on_error": "stop"})


@pytest.mark.parametrize("payload", [{"message": []}, {"additionalContext": {}}, {"hookSpecificOutput": []}])
def test_malformed_output_is_rejected(payload):
    with pytest.raises(ValueError):
        HookResponse.from_dict(payload)


@pytest.mark.asyncio
async def test_async_stdout_is_discarded(monkeypatch):
    proc = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(None, b"")))
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", spawn)
    await HookRunner()._execute_async(HookEntry(command="synthetic", async_=True), "test", ".", "PreTurn", "{}")
    assert spawn.call_args.kwargs["stdout"] == asyncio.subprocess.DEVNULL


@pytest.mark.asyncio
async def test_documented_timing_plugin_records_shutdown_without_injecting_it(tmp_path):
    example = Path(__file__).resolve().parents[3] / "docs/examples/hook-timing"
    plugin_dir = tmp_path / "timing plugin"
    shutil.copytree(example, plugin_dir)
    hooks = HooksConfig.from_dict(json.loads((plugin_dir / "hooks/hooks.json").read_text()))
    runner = HookRunner(workspace=str(tmp_path))
    runner.register_plugin_hooks(LoadedPlugin(
        name="hook-timing", manifest=PluginManifest(name="hook-timing"),
        path=str(plugin_dir), source="test", hooks_config=hooks,
    ))
    startup, = await runner.run_with_result("SessionStart", {"session_id": "synthetic-session"})
    assert startup.additional_context.startswith("Session started at ")
    preturn, = await runner.run_with_result("PreTurn")
    assert preturn.additional_context
    shutdown, = await runner.run_with_result("SessionEnd", {"session_id": "synthetic-session", "exit_reason": "normal"})
    assert shutdown.message.startswith("Session ended at ")
    assert shutdown.additional_context is None
    record_path, = (plugin_dir / ".timing").glob("*.json")
    record = json.loads(record_path.read_text())
    assert record["elapsed_seconds"] >= 0
    assert record["exit_reason"] == "normal"