"""Real child processes verify targeted cancellation and loop responsiveness."""

import asyncio
import shlex
import sys

import psutil
import pytest
from agents import RunContextWrapper
from agents.tool_context import ToolContext

from siada.foundation.code_agent_context import CodeAgentContext
from siada.services.agent_control import AgentControl
from siada.tools.coder.run_cmd import run_cmd


@pytest.mark.asyncio
async def test_interrupt_kills_only_own_agent_process_and_settles_worker(tmp_path):
    control = AgentControl("root")

    async def command(name):
        context = CodeAgentContext(root_dir=str(tmp_path), is_subagent=True)
        import json
        script = f"import pathlib,time; pathlib.Path('{name}.ready').touch(); time.sleep(30)"
        arguments = json.dumps({
            "command": f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}",
            "cwd": str(tmp_path), "timeout": 30,
        })
        wrapper = ToolContext.from_agent_context(
            RunContextWrapper(context=context), f"command-{name}",
            tool_name="run_cmd", tool_arguments=arguments,
        )
        return await run_cmd.on_invoke_tool(wrapper, arguments)

    control.register("a", "root", lambda _: command("a"))
    control.register("b", "root", lambda _: command("b"))
    first = control.start("a", "work")
    second = control.start("b", "work")
    async with asyncio.timeout(8):
        while not all((tmp_path / f"{name}.ready").exists() for name in ("a", "b")):
            await asyncio.sleep(0.02)
    process_a = next(iter(control._get("a").command_scope.processes))
    process_b = next(iter(control._get("b").command_scope.processes))
    await control.interrupt("a")
    assert first.cancelled()
    assert not psutil.pid_exists(process_a.pid)
    assert not second.done()
    assert psutil.pid_exists(process_b.pid)
    await control.close("root")
    assert second.cancelled()
    assert not psutil.pid_exists(process_b.pid)