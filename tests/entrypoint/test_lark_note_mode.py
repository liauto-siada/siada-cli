"""Exercise Lark note routing and the desktop notebook's shared storage."""

import asyncio
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from siada.agent_hub.proactive.daemon import SiadaDaemon
from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from siada.entrypoint.interaction.lark_controller import LarkController
from siada.im.models import IMMessage
from siada.services.proactive.business_services.journal import JournalService


def make_controller(state_dir):
    controller = LarkController({"lark": {"access": {"allow_from": ["ou_owner"]}}})
    controller._get_im_state_dir = lambda: state_dir
    controller._card_sender = AsyncMock()
    controller._build_running_config = Mock()
    controller._session_resolver.resolve_session = AsyncMock()
    controller._agent_executor.cancel_active_task = AsyncMock()
    controller._agent_executor.dispatch_task = Mock()
    return controller


def message(content, *, chat="oc_private", user="ou_owner", message_id="om_message",
            content_type="text", chat_type="p2p", raw=None):
    return IMMessage(
        request_id="event", platform="lark", user_id=user, chat_id=chat,
        chat_type=chat_type, content_type=content_type, content=content, timestamp=0,
        message_id=message_id, raw=raw or {},
    )


def media_message(kind):
    key = "image_key" if kind == "image" else "file_key"
    raw = {"event": {"message": {"content": json.dumps({key: kind})}}}
    return message("", content_type=kind, message_id=f"om_{kind}", raw=raw)


def reply(controller):
    return controller._card_sender.send_im.await_args.args[2]


@pytest.fixture
def isolated_im_state(tmp_path, monkeypatch):
    monkeypatch.setattr("siada.foundation.constants.SIADA_HOME", tmp_path)
    monkeypatch.setattr("siada.entrypoint.interaction.lark_controller.setup_im_logger", lambda: None)
    monkeypatch.setattr(LarkController, "_init_routing", lambda self: None)
    return tmp_path


@pytest.mark.asyncio
async def test_mode_persists_per_chat_and_can_resume_agent(isolated_im_state):
    controller = make_controller(isolated_im_state)
    await controller._handle_message(message("/mode"))
    assert "当前模式：agent" in reply(controller)
    await controller._handle_message(message("/mode note"))
    assert "已切换到 note" in reply(controller)
    controller._build_running_config.assert_not_called()

    controller = make_controller(isolated_im_state)
    writer = AsyncMock(return_value=1)
    controller.set_note_writer(writer)
    await controller._handle_message(message("/mode unknown"))
    assert "当前模式：note" in reply(controller)
    await controller._handle_message(message("/mode", chat="oc_other"))
    assert "当前模式：agent" in reply(controller)
    note = message("周五复盘\n  保留换行")
    await controller._handle_message(note)
    assert writer.await_args.args[1] == note.content
    assert "已保存" in reply(controller)
    controller._build_running_config.assert_not_called()
    controller._agent_executor.cancel_active_task.assert_not_awaited()

    await controller._handle_message(message("/mode agent"))
    assert "已切换到 agent" in reply(controller)
    agent = make_controller(isolated_im_state)
    session = Mock(session_id="session")
    agent._session_resolver.resolve_session.return_value = (session, note)
    await agent._handle_message(note)
    agent._agent_executor.dispatch_task.assert_called_once_with(note, session, note.chat_id)


@pytest.mark.asyncio
async def test_note_mode_checks_permissions_and_reports_unwritten_messages(isolated_im_state):
    controller = make_controller(isolated_im_state)
    writer = AsyncMock(side_effect=RuntimeError("synthetic failure"))
    controller.set_note_writer(writer)
    await controller._handle_message(message("/mode note", user="ou_other"))
    assert "Access denied" in reply(controller)
    await controller._handle_message(message("/mode note"))
    for unsupported in (message("", content_type="image"), message("   "), message("字" * 10001)):
        await controller._handle_message(unsupported)
        assert "已保存" not in reply(controller)
    writer.assert_not_awaited()
    await controller._handle_message(message("待保存"))
    assert "未能保存" in reply(controller)
    controller._build_running_config.assert_not_called()
    await controller._handle_message(message("/mode"))
    assert "当前模式：note" in reply(controller)
    group_mode = message("/mode note", chat="oc_group", chat_type="group")
    controller._group_handler = AsyncMock()
    controller._group_handler.gate_group_message.return_value = group_mode
    await controller._handle_message(group_mode)
    assert "请在与 Siada 机器人的私聊中" in reply(controller)


@pytest.mark.asyncio
async def test_feishu_note_is_visible_in_shared_notebook_api(isolated_im_state, monkeypatch):
    # Keep the real journal runtime and storage while disabling unrelated background work.
    monkeypatch.setattr(ProactiveWebServices, "start", lambda self: self.runtime.start())
    model = AsyncMock(side_effect=AssertionError("Unexpected model call"))
    monkeypatch.setattr(JournalService, "call_model", model)
    services = ProactiveWebServices(isolated_im_state)
    web = ProactiveWebRuntime(ClientConfig(True, 0), isolated_im_state, services=services)
    daemon = SiadaDaemon(workspace=str(isolated_im_state))
    daemon._proactive_web = web
    controller = make_controller(isolated_im_state)
    resources = {
        "image": (b"image bytes", "照片.png", "image/png"),
        "audio": (b"OggS voice bytes", "", "application/octet-stream"),
        "file": (b"<html>keep the original bytes</html>", "记录.html", "text/html"),
    }

    def download(request):
        kind = request.file_key
        assert request.type == ("image" if kind == "image" else "file")
        data, name, mime = resources[kind]
        return SimpleNamespace(
            success=lambda: True, file=BytesIO(data), file_name=name,
            raw=SimpleNamespace(headers={"Content-Type": mime}),
        )

    resource_api = SimpleNamespace(get=Mock(side_effect=download))
    client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message_resource=resource_api)))
    controller._card_sender._get_lark_client = Mock(return_value=client)
    monkeypatch.setattr(LarkController, "create_if_configured", lambda: controller)
    daemon._initialize_im_controllers()
    assert daemon.im_controllers == [controller]
    web.start()
    try:
        status = await asyncio.to_thread(web.wait_for_listener)
        assert status["business_ready"], status
        await controller._handle_message(message("/mode note"))
        note = message("出差观察\n原文保留")
        await controller._handle_message(note)
        assert "已保存" in reply(controller)
        await controller._handle_message(note)
        assert "已保存" in reply(controller)
        for kind in resources:
            await controller._handle_message(media_message(kind))
            assert "已保存" in reply(controller)
        await controller._handle_message(media_message("image"))
        assert "已保存" in reply(controller)
        async with httpx.AsyncClient(base_url=status["url"], trust_env=False) as client:
            result = (await client.get("/api/entries")).raise_for_status().json()
            assert result["total"] == 4
            assert [(item["entry"]["content"], item["entry"]["record_type"])
                    for item in result["items"] if "attachment" not in item] == [(note.content, "raw")]
            for item in result["items"][:3]:
                attachment = item["attachment"]
                kind = attachment["kind"]
                path = f"/api/entries/{item['entry']['id']}/attachment"
                response = (await client.get(path)).raise_for_status()
                assert response.content == resources[kind][0]
                assert response.headers["content-type"] == {
                    "image": "image/png", "audio": "audio/ogg", "file": "application/octet-stream",
                }[kind]
                assert response.headers["cross-origin-resource-policy"] == "same-origin"
                download_response = (await client.get(path, params={"download": True})).raise_for_status()
                assert download_response.headers["content-disposition"].startswith("attachment;")
                assert download_response.content == resources[kind][0]
                if kind == "file":
                    response = await client.request(
                        "DELETE", path.removesuffix("/attachment"), json={}, headers={"Origin": status["url"]},
                    )
                    assert response.status_code == 200
                    assert (await client.get(path)).status_code == 404
        assert resource_api.get.call_count == 4
        assert services.runtime.storage.run_records() == []
        model.assert_not_awaited()
    finally:
        await asyncio.to_thread(web.stop)