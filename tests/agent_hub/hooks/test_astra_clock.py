from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from agents import RunContextWrapper
from agents.tool_context import ToolContext

from siada.agent_hub.coder.sub_task_agent import SubTaskAgent
from siada.services.sub_agent_run_config import adapt_fork_tools_for_effective_model
from siada.tools.coder import run_cmd, run_powershell
from siada.tools.coder.clock import curr_time


@pytest.mark.asyncio
async def test_clock_tool_returns_plain_utc():
    ctx = ToolContext(context=None, tool_name="curr_time", tool_call_id="t1", tool_arguments="{}")
    assert curr_time.qualified_name == curr_time.name == "curr_time"
    assert curr_time.params_json_schema["properties"] == {}
    result = await curr_time.on_invoke_tool(ctx, "{}")
    from datetime import datetime
    datetime.strptime(result, "It is %Y-%m-%d %H:%M:%S UTC.")


CLOCK_MODELS = [
    ("gpt-6.3-astra", True), ("AZURE-GPT_6_3_ASTRA", True),
    ("vendor/gpt-6.3-astra-preview", True), ("gpt-6.3", True), ("gpt-6.3-sol", True),
    ("gpt-6.4-astra", True), ("gpt-6.10-luna", True), ("gpt-7", True),
    ("gpt-6.2-astra", False), ("astra", False), ("claude-sonnet", False),
    ("vendor/xgpt-6.3-astra", False),
]


@pytest.mark.parametrize("model, enabled", CLOCK_MODELS)
def test_clock_model_isolation(model, enabled):
    sub = SubTaskAgent(model_name=model)
    assert (curr_time in sub.tools) is enabled
    for inherited in ([run_cmd.run_cmd], [run_cmd.run_cmd, curr_time]):
        before = list(inherited)
        forked = adapt_fork_tools_for_effective_model(inherited, model)
        assert forked.count(curr_time) == int(enabled)
        assert inherited == before


@pytest.mark.parametrize("model, enabled", CLOCK_MODELS)
@pytest.mark.parametrize("shell", [run_cmd, run_powershell])
def test_command_wall_time_by_model(monkeypatch, tmp_path, model, enabled, shell):
    ctx = RunContextWrapper(SimpleNamespace(
        model_run_config=SimpleNamespace(model_name=model), root_dir=str(tmp_path),
    ))
    clock = Mock(side_effect=[10.0, 11.125])
    monkeypatch.setattr(run_cmd, "perf_counter", clock)
    monkeypatch.setattr(shell, "perf_counter", clock)
    output = "first\nsecond"
    if shell is run_cmd:
        monkeypatch.setattr(shell, "run_cmd_impl", Mock(return_value=(2, output)))
        result = shell._run_cmd_impl_tool(ctx, "example")
    else:
        monkeypatch.setattr(shell, "run_powershell_impl", Mock(return_value=(2, output)))
        result = shell._run_powershell_impl_tool(ctx, "example")
    assert result.output == output and result.code == 2
    if enabled:
        assert str(result) == f"Wall time: 1.1250 seconds\nProcess exited with code 2\nOutput:\n{output}"
    else:
        assert str(result) == str((2, output))
        clock.assert_not_called()