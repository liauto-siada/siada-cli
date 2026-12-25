"""Exercise Lark resume with real session routing, storage, and runtime leases."""

import asyncio
import sys
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from siada.entrypoint.interaction.lark_controller import LarkController
from siada.entrypoint.interaction.running_config import RunningConfig
from siada.im.models import IMMessage
from siada.models.model_run_config import ModelRunConfig
from siada.services.agent_control import get_agent_control
from siada.services.file_session import FileSession
from siada.services.session_runtime_state import load_state
from siada.session.session_manager import RunningSessionManager
from siada.session.session_models import RunningSession
from siada.tools.agent.subagent_async import (
    register_background_subtask,
    wait_for_background_launch,
    wait_for_session_background_subtasks,
)
from siada.utils import DirectoryUtils

CHAT = "oc_synthetic"
HISTORY = {"role": "user", "content": "Synthetic old conversation"}
IDLE_TIMEOUT = 86400


@pytest.fixture
def lark(baseline, monkeypatch, tmp_path):
    workspace = str(baseline.workspace("lark"))
    config = {"lark": {"workspace": workspace, "access": {
        "dm_policy": "open", "group_policy": "open", "idle_session_timeout": IDLE_TIMEOUT,
    }}}
    monkeypatch.setattr(DirectoryUtils, "get_global_temp_dir", lambda: str(tmp_path))
    monkeypatch.setattr(LarkController, "_get_im_state_dir", lambda self: tmp_path / "im")
    monkeypatch.setattr("siada.entrypoint.interaction.lark_controller.setup_im_logger", lambda: None)
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda *args: {})
    monkeypatch.setattr("siada.provider.provider_factory.stop_provider_admission", lambda: None)
    monkeypatch.setattr(RunningSessionManager, "_create_telemetry_hook", lambda *args: None)
    monkeypatch.setattr(LarkController, "_resolve_preferred_language", lambda self: "en")
    monkeypatch.setattr(LarkController, "_register_mcp_config", lambda self: None)
    monkeypatch.setattr(LarkController, "_bootstrap_routing_from_email", AsyncMock())
    monkeypatch.setattr(LarkController, "_build_running_config", lambda self: RunningConfig(
        workspace=workspace, io=self._lark_io, llm_config=ModelRunConfig("baseline-model"),
        agent_name="baseline-agent",
    ))

    async def receive():
        queue = asyncio.Queue()
        while True:
            yield await queue.get()

    monkeypatch.setattr(LarkController, "_create_transport", lambda self: SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(), receive=receive,
    ))

    @asynccontextmanager
    async def start():
        controller = LarkController(config)
        await controller.start()
        try:
            monkeypatch.setattr(controller._card_sender, "send_im", AsyncMock())
            monkeypatch.setattr(controller._card_sender, "remove_typing", AsyncMock())
            monkeypatch.setattr(controller._agent_executor, "dispatch_task", Mock())
            yield controller
        finally:
            await controller.stop()

    return start


async def _send(controller: LarkController, content: str, chat_type: str = "p2p") -> None:
    await controller._handle_message(IMMessage(
        request_id="synthetic-request", platform="lark", user_id="synthetic-user",
        chat_id=CHAT, chat_type=chat_type, content_type="text", content=content,
        timestamp=time.time(), sender_open_id="ou_synthetic", mentioned_bot=chat_type == "group",
    ))


async def _save_session(session: RunningSession) -> FileSession:
    store = session.openai_session
    await store.add_items([HISTORY])
    await store.migrate_legacy_context(allow_history_only=True)
    return store


def _replies(controller: LarkController) -> list[str]:
    return [call.args[2] for call in controller._card_sender.send_im.await_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["clear", "idle"])
@pytest.mark.parametrize("chat_type", ["p2p", "group"])
async def test_resume_reattaches_detached_runtime_with_pending_subagent(lark, baseline, switch, chat_type):
    async with lark() as controller:
        is_group = chat_type == "group"
        session = controller.create_new_session(
            CHAT, controller._build_running_config(), is_single_chat=not is_group,
        )
        store = await _save_session(session)
        sid = session.session_id
        context = baseline.context(session)
        context.bound_session_id = sid
        control = get_agent_control(sid)
        control.bind_root(context)
        release = asyncio.Event()

        async def child(_instruction):
            await release.wait()
            return "Synthetic background result"

        control.register("sa_synthetic", sid, child)
        task_id = register_background_subtask(
            context, lambda: control.start("sa_synthetic", "Synthetic background work"),
        )
        await asyncio.wait_for(wait_for_background_launch(sid, task_id), timeout=5)
        before = load_state(store.session_folder, sid)

        if switch == "clear":
            await _send(controller, "/clear", chat_type)
            assert any("New task session created" in reply for reply in _replies(controller))
        else:
            controller._last_activity_ts[CHAT] = time.time() - IDLE_TIMEOUT - 1
            await _send(controller, "Return after idle", chat_type)
            assert any(f"/resume {sid}" in reply for reply in _replies(controller))
        new_sid = controller._get_routed_session_id(CHAT, is_group=is_group)
        assert new_sid and new_sid != sid
        assert sid not in controller._session_cache

        await _send(controller, f"/resume {sid}", chat_type)
        assert controller._get_routed_session_id(CHAT, is_group=is_group) == sid
        assert controller._session_cache[sid] is session
        assert load_state(store.session_folder, sid)["resume_event"] == before["resume_event"]
        assert control.snapshot("sa_synthetic").status == "running"

        release.set()
        assert await wait_for_session_background_subtasks(sid, timeout=5)
        state = load_state(store.session_folder, sid)
        assert state["background_tasks"][task_id]["result_status"] == "completed"
        assert any("Synthetic background result" in note for note in state["pending_notifications"])


@pytest.mark.asyncio
async def test_resume_preserves_routing_when_another_process_holds_lease(lark, baseline):
    target = baseline.session("session-terminal", baseline.workspace("terminal"))
    store = await _save_session(target)
    lease_path = store.session_folder / "managed_agents" / ".runtime.lease"
    lease_path.parent.mkdir()
    async with lark() as controller:
        current = controller.create_new_session(CHAT, controller._build_running_config(), is_single_chat=True)
        holder = await asyncio.create_subprocess_exec(
            sys.executable, "-c",
            "import sys; from filelock import FileLock; "
            "lock = FileLock(sys.argv[1]); lock.acquire(); print('ready', flush=True); sys.stdin.read()",
            str(lease_path), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        try:
            assert await asyncio.wait_for(holder.stdout.readline(), timeout=5) == b"ready\n"
            await _send(controller, f"/resume {target.session_id}")
            assert controller._get_routed_session_id(CHAT) == current.session_id
            assert "currently in use" in _replies(controller)[-1]
        finally:
            holder.stdin.close()
            try:
                await asyncio.wait_for(holder.wait(), timeout=5)
            except TimeoutError:
                holder.kill()
                await holder.wait()
                raise

        await _send(controller, f"/resume {target.session_id}")
        assert controller._get_routed_session_id(CHAT) == target.session_id
        resumed = controller._session_cache[target.session_id]
        assert resumed.siada_config.workspace == target.siada_config.workspace
        assert HISTORY in await resumed.openai_session.get_items()


@pytest.mark.asyncio
async def test_resume_does_not_adopt_live_session_with_different_io(lark, baseline):
    target = baseline.session("session-terminal", baseline.workspace("terminal"))
    await _save_session(target)
    async with lark() as controller:
        current = controller.create_new_session(
            CHAT, controller._build_running_config(), is_single_chat=True,
        )
        get_agent_control(target.session_id).bind_root(baseline.context(target))

        await _send(controller, f"/resume {target.session_id}")
        assert controller._get_routed_session_id(CHAT) == current.session_id
        assert target.session_id not in controller._session_cache
        assert "currently in use" in _replies(controller)[-1]

        await _send(controller, "/resume missing-session")
        assert controller._get_routed_session_id(CHAT) == current.session_id
        assert "may not exist" in _replies(controller)[-1]


@pytest.mark.asyncio
async def test_resume_loads_from_disk_after_controller_restart(lark, baseline):
    async with lark() as controller:
        old = controller.create_new_session(CHAT, controller._build_running_config(), is_single_chat=True)
        await _save_session(old)
        get_agent_control(old.session_id).bind_root(baseline.context(old))
        await _send(controller, "/clear")

    async with lark() as restarted:
        await _send(restarted, f"/resume {old.session_id}")
        assert restarted._get_routed_session_id(CHAT) == old.session_id
        resumed = restarted._session_cache[old.session_id]
        assert resumed is not old
        assert HISTORY in await resumed.openai_session.get_items()
        assert resumed.state.pending_runtime_state["resume_event"]