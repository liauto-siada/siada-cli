"""Page management commands bypass terminal UI setup and verify local identity."""

import uuid
from unittest.mock import MagicMock

import pytest

from siada.config.config_loader import ClientConfig, Config
from siada.entrypoint.helpers import daemon_commands


@pytest.fixture
def status():
    from siada.foundation.constants import SIADA_HOME
    return {
        "status": "static_ready", "pid": 1234, "port": 51987,
        "url": "http://127.0.0.1:51987", "http_ready": True,
        "business_ready": False, "preferred_port": 4173, "port_changed": True,
        "instance_id": str(uuid.uuid4()), "interface_version": 1,
        "data_space": str(SIADA_HOME.resolve()),
    }


@pytest.mark.parametrize("option, handler_name", [
    ("--open-web", "handle_open_web"), ("--daemon-status", "handle_daemon_status"),
    ("--web-url", "handle_web_url"),
    ("--stop-daemon", "handle_stop_daemon"), ("--restart-daemon", "handle_restart_daemon"),
])
def test_management_never_runs_node_install_or_terminal_ui(monkeypatch, option, handler_name):
    from siada.entrypoint import launch_ui_with_acp as launcher
    handler = MagicMock(return_value=0)
    monkeypatch.setattr(daemon_commands, handler_name, handler)
    monkeypatch.setattr("sys.argv", ["siada-cli", option])
    setup = MagicMock(side_effect=AssertionError("must not set up Node"))
    monkeypatch.setattr(launcher, "_run_first_time_setup_if_needed", setup)
    monkeypatch.setattr(launcher, "_launch_ui", setup)
    assert launcher.main() == 0
    handler.assert_called_once()
    setup.assert_not_called()


@pytest.mark.parametrize("option", [
    "--open-web", "--web-url", "--daemon-status", "--stop-daemon", "--restart-daemon",
])
def test_management_options_after_separator_are_literal_messages(monkeypatch, tmp_path, option):
    from siada.entrypoint import launch_ui_with_acp as launcher

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["siada-cli", "--", option])
    handlers = [
        "handle_open_web", "handle_web_url", "handle_daemon_status",
        "handle_stop_daemon", "handle_restart_daemon",
    ]
    for name in handlers:
        monkeypatch.setattr(daemon_commands, name, MagicMock(
            side_effect=AssertionError("literal message must not manage services"),
        ))
    monkeypatch.setattr(launcher, "_run_first_time_setup_if_needed", lambda: None)
    monkeypatch.setattr(launcher, "_check_resume_workspace", lambda *args: 0)
    launch_ui = MagicMock(return_value=0)
    monkeypatch.setattr(launcher, "_launch_ui", launch_ui)
    monkeypatch.setattr(launcher, "_run_backend", MagicMock(
        side_effect=AssertionError("literal message must launch the UI"),
    ))

    assert launcher.main() == 0
    assert launch_ui.call_args.args[1].initial_prompt == option


def test_open_web_uses_discovered_url_and_reports_static_scope(monkeypatch, status, capsys):
    monkeypatch.setattr("siada.config.config_loader.load_conf", lambda: Config(
        client_config=ClientConfig(True, 4173),
    ))
    manager = MagicMock()
    monkeypatch.setattr("siada.agent_hub.proactive.daemon_manager.DaemonManager", lambda *args: manager)
    monkeypatch.setattr(daemon_commands, "_wait_for_web_status", lambda *args: status)
    opener = MagicMock(return_value=True)
    monkeypatch.setattr("webbrowser.open", opener)
    assert daemon_commands.handle_open_web() == 0
    manager.ensure_daemon.assert_called_once()
    opener.assert_called_once_with(status["url"])
    assert "business services are not connected" in capsys.readouterr().out


def test_open_disabled_web_does_not_start_daemon(monkeypatch, capsys):
    monkeypatch.setattr("siada.config.config_loader.load_conf", lambda: Config())
    manager = MagicMock()
    monkeypatch.setattr("siada.agent_hub.proactive.daemon_manager.DaemonManager", manager)
    assert daemon_commands.handle_open_web() == 1
    manager.assert_not_called()
    assert "client.enabled: true" in capsys.readouterr().err


@pytest.mark.parametrize("ready", [True, False])
def test_web_url_only_prints_a_ready_journal_origin(monkeypatch, status, capsys, ready):
    monkeypatch.setattr("siada.config.config_loader.load_conf", lambda: Config(
        client_config=ClientConfig(True),
    ))
    monkeypatch.setattr("siada.agent_hub.proactive.daemon_manager.DaemonManager", MagicMock())
    status["business_ready"] = ready
    monkeypatch.setattr(daemon_commands, "_wait_for_web_status", lambda *args: status)
    opener = MagicMock()
    monkeypatch.setattr("webbrowser.open", opener)
    assert daemon_commands.handle_web_url() == (0 if ready else 1)
    assert capsys.readouterr().out == (status["url"] + "\n" if ready else "")
    opener.assert_not_called()


@pytest.mark.parametrize("state", ["disabled", "unavailable"])
def test_running_disabled_or_failed_web_does_not_open(monkeypatch, status, state):
    monkeypatch.setattr("siada.config.config_loader.load_conf", lambda: Config(
        client_config=ClientConfig(True),
    ))
    monkeypatch.setattr("siada.agent_hub.proactive.daemon_manager.DaemonManager", MagicMock())
    status["status"] = state
    monkeypatch.setattr(daemon_commands, "_wait_for_web_status", lambda *args: status)
    opener = MagicMock()
    monkeypatch.setattr("webbrowser.open", opener)
    assert daemon_commands.handle_open_web() == 1
    opener.assert_not_called()


@pytest.mark.parametrize("field, value", [
    ("url", "http://evil.example:51987"), ("interface_version", 999),
    ("interface_version", True),
    ("data_space", "/another/user"), ("port", True), ("instance_id", "invalid"),
])
def test_foreign_or_invalid_listener_identity_is_rejected(status, field, value):
    status[field] = value
    with pytest.raises((ValueError, KeyError)):
        daemon_commands._validate_web_address(status)


def test_wait_ignores_stale_daemon_pid(monkeypatch, status):
    old = {**status, "pid": 999}
    responses = iter([old, status])
    monkeypatch.setattr(daemon_commands, "_query_web_status", lambda: next(responses))
    monkeypatch.setattr(daemon_commands.time, "sleep", lambda delay: None)
    manager = MagicMock()
    manager.get_pid.return_value = status["pid"]
    assert daemon_commands._wait_for_web_status(manager, 1) == status


def test_wait_timeout_is_bounded(monkeypatch):
    monkeypatch.setattr(daemon_commands, "_query_web_status", lambda: None)
    with pytest.raises(TimeoutError):
        daemon_commands._wait_for_web_status(MagicMock(), 0)


def test_argument_parser_accepts_web_management():
    from siada.entrypoint.args_parser.args import SiadaArgs, get_parser
    parser = get_parser(git_root=None, default_config_files=[])
    args = SiadaArgs(parser.parse_args(["--open-web"]))
    assert args.open_web