from unittest.mock import MagicMock, Mock

import pytest
from agents.tool_context import ToolContext

from siada.agent_hub.coder.code_gen_agent import CodeGenAgent
from siada.config import conf_store
from siada.foundation.code_agent_context import CodeAgentContext
from siada.tools.lark import lark_tools


@pytest.mark.parametrize(
    ("config", "has_relay", "expected"),
    [
        ("", True, True),
        ("", False, False),
        ("lark: {mode: relay, enabled: true}", True, True),
        ("lark: {mode: relay, enabled: false}", True, False),
        ("lark: {mode: relay}", False, False),
        ("lark: {mode: invalid}", True, False),
        ("lark: {mode: direct, direct: {app_id: example}}", False, False),
        ("lark: {mode: direct, direct: {app_id: example, app_secret: example}}", False, True),
    ],
)
def test_lark_tool_registration_uses_local_config(tmp_path, monkeypatch, config, has_relay, expected):
    config_path = tmp_path / "conf.yaml"
    config_path.write_text(config, encoding="utf-8")
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: config_path)
    monkeypatch.setattr(lark_tools, "_HAS_INTERNAL", has_relay)
    ipc_factory = Mock(side_effect=AssertionError("Registration must not call IPC"))
    monkeypatch.setattr(lark_tools, "DaemonIPCClient", ipc_factory)

    expected_tools = ["send_lark_notification"] if expected else []
    assert [tool.name for tool in lark_tools.get_available_lark_tools()] == expected_tools
    ipc_factory.assert_not_called()


@pytest.mark.asyncio
async def test_coder_keeps_notification_tool_as_daemon_becomes_ready(tmp_path, monkeypatch):
    config_path = tmp_path / "conf.yaml"
    config_path.write_text("lark: {mode: relay, enabled: true}", encoding="utf-8")
    monkeypatch.setattr(conf_store, "get_conf_path", lambda: config_path)
    monkeypatch.setattr(lark_tools, "_HAS_INTERNAL", True)
    ipc_client = Mock(is_connected=True)
    ipc_client.lark_status.return_value = {"active": False}
    ipc_client.send_lark_notification.return_value = {
        "sent": False, "reason": "no active LarkController available",
    }
    ipc_factory = MagicMock()
    ipc_factory.return_value.__enter__.return_value = ipc_client
    monkeypatch.setattr(lark_tools, "DaemonIPCClient", ipc_factory)

    context = CodeAgentContext(root_dir=str(tmp_path))
    first_agent = CodeGenAgent()
    first_agent.configure_tools_for_context(context)
    first_tools = [tool.name for tool in first_agent.tools]
    notification = next(tool for tool in first_agent.tools if tool.name == "send_lark_notification")
    ipc_factory.assert_not_called()

    arguments = '{"message":"example"}'
    tool_context = ToolContext(
        context=context, tool_name=notification.name, tool_call_id="notification-test", tool_arguments=arguments,
    )
    result = await notification.on_invoke_tool(tool_context, arguments)
    assert result == "Error: Notification not sent. Reason: no active LarkController available"

    ipc_client.lark_status.return_value = {"active": True}
    ipc_client.send_lark_notification.return_value = {"sent": True, "status": "queued"}
    next_agent = CodeGenAgent()
    next_agent.configure_tools_for_context(context)

    assert [tool.name for tool in next_agent.tools] == first_tools
    assert await notification.on_invoke_tool(tool_context, arguments) == "Notification queued for delivery to Lark chat."
    ipc_client.lark_status.assert_not_called()
