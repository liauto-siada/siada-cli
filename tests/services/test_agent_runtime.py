"""Controller bridge teardown drains live agent trees on the owning loop."""

import asyncio
from unittest.mock import AsyncMock

from siada.services.agent_control import get_agent_control
from siada.services.agent_runtime import AgentRuntime


def test_runtime_shared_loop_and_shutdown_cancel_children(monkeypatch):
    monkeypatch.setattr(
        "siada.provider.provider_factory.shutdown_provider_runtime", AsyncMock(),
    )

    class Runtime(AgentRuntime):
        pass

    Runtime._ensure_dedicated_loop()
    loop = Runtime._dedicated_loop
    Runtime._ensure_dedicated_loop()
    assert Runtime._dedicated_loop is loop

    async def start():
        control = get_agent_control("runtime-test")
        control.register("child", "runtime-test", lambda _: asyncio.sleep(100))
        task = control.start("child", "work")
        await asyncio.sleep(0)
        return control, task

    _, task = asyncio.run_coroutine_threadsafe(start(), loop).result(timeout=5)
    Runtime._cleanup_dedicated_loop()
    assert loop.is_closed()
    assert task.cancelled()
    assert Runtime._dedicated_loop is None