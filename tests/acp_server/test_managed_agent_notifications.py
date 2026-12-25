"""Native ACP uses the same bounded reasoning-entry protocol as the TUI."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from siada.acp_server.runtime import SiadaTurnRunner
from siada.services.agent_control import current_agent_control, get_agent_control
from siada.services.managed_agent_session import ManagedAgentSession
from siada.tools.agent import sub_agent_notifier


@pytest.mark.asyncio
async def test_native_control_sender_forwards_cumulative_entries_without_full_history(monkeypatch):
    runner = SiadaTurnRunner.__new__(SiadaTurnRunner)
    runner._closing = False
    runner._sessions = {"root": SimpleNamespace(session=object())}
    runner._conn = SimpleNamespace(ext_notification=AsyncMock())
    runner._trajectory_tasks = set()
    context = SimpleNamespace(root_session_id="root", session_id="root", session=None)
    monkeypatch.setattr(
        "siada.services.siada_runner.SiadaRunner.find_session_context", lambda _: context,
    )
    monkeypatch.setattr(sub_agent_notifier, "_send_notification", lambda *_: None)
    await runner.control_agent({"rootId": "root", "agentId": "root", "action": "get"})
    control = get_agent_control("root")
    session = ManagedAgentSession("sa_a")
    session.note("message", "earlier transcript")
    control.register("sa_a", "root", lambda _: None, session=session)
    token = current_agent_control.set(control)
    try:
        sub_agent_notifier.push_sub_agent_message(
            "sa_a", "thinking", "latest text", entry_id="r1", is_complete=True,
        )
        await asyncio.gather(*runner._trajectory_tasks)
        notification = runner._conn.ext_notification.call_args
        assert notification.args[0] == "context/agentEntry"
        assert notification.args[1] == {
            "rootId": "root", "agentId": "sa_a", "sequence": 2,
            "entry": {
                "id": "r1", "kind": "thinking", "text": "latest text",
                "isComplete": True, "historyIndex": 1,
            },
        }
        assert not runner._trajectory_tasks
    finally:
        current_agent_control.reset(token)