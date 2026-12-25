"""Tests for SiadaDaemon – lifecycle and scheduler integration."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from siada.agent_hub.proactive.daemon import SiadaDaemon

_LOAD_CONF = "siada.config.config_loader.load_conf"
_SCHEDULER_CLS = "siada.agent_hub.proactive.scheduler.ProactiveScheduler"


def _make_daemon(tmp_path: Path) -> SiadaDaemon:
    return SiadaDaemon(
        pid_file=tmp_path / "daemon.pid",
        workspace=str(tmp_path),
    )


# ---------------------------------------------------------------------------
# Initialization
# ---------------------------------------------------------------------------


class TestDaemonInit:

    def test_default_workspace_is_siada_home_tmp(self, tmp_path):
        from siada.foundation.constants import SIADA_HOME
        d = SiadaDaemon(pid_file=tmp_path / "d.pid")
        assert d.workspace == str(SIADA_HOME / "workspace" / "tmp")

    def test_custom_workspace_is_stored(self, tmp_path):
        d = _make_daemon(tmp_path)
        assert d.workspace == str(tmp_path)

    def test_scheduler_is_none_before_start(self, tmp_path):
        assert _make_daemon(tmp_path).scheduler is None

    def test_running_is_false_before_start(self, tmp_path):
        assert _make_daemon(tmp_path).running is False


# ---------------------------------------------------------------------------
# initialize_components
# ---------------------------------------------------------------------------


class TestInitializeComponents:

    def test_creates_scheduler_with_proactive_config_and_workspace(self, tmp_path):
        d = _make_daemon(tmp_path)
        d.setup_logging()

        mock_config = MagicMock()
        mock_scheduler = MagicMock()

        with patch(_LOAD_CONF, return_value=mock_config), \
             patch(_SCHEDULER_CLS, return_value=mock_scheduler) as mock_cls:
            d.initialize_components()

        mock_cls.assert_called_once_with(
            config=mock_config.proactive_config,
            workspace=str(tmp_path),
        )
        assert d.scheduler is mock_scheduler


# ---------------------------------------------------------------------------
# start: scheduler lifecycle
# ---------------------------------------------------------------------------


class TestDaemonStart:

    def _start_with_mock_scheduler(self, d: SiadaDaemon, mock_scheduler):
        """Run daemon.start() with scheduler and run_loop both mocked."""
        with patch(_LOAD_CONF, return_value=MagicMock()), \
             patch(_SCHEDULER_CLS, return_value=mock_scheduler), \
             patch.object(d, "run_loop"):
            return d.start()

    def test_start_calls_scheduler_start(self, tmp_path):
        d = _make_daemon(tmp_path)
        mock_scheduler = MagicMock()
        result = self._start_with_mock_scheduler(d, mock_scheduler)
        assert result is True
        mock_scheduler.start.assert_called_once()

    def test_start_writes_pid_file(self, tmp_path):
        d = _make_daemon(tmp_path)
        self._start_with_mock_scheduler(d, MagicMock())
        assert (tmp_path / "daemon.pid").exists()

    def test_start_returns_false_when_already_running(self, tmp_path):
        d = _make_daemon(tmp_path)
        (tmp_path / "daemon.pid").write_text("99999\n")
        with patch("os.kill"):  # pretend PID is alive
            result = d.start()
        assert result is False

    def test_start_returns_false_on_config_load_error(self, tmp_path):
        d = _make_daemon(tmp_path)
        with patch(_LOAD_CONF, side_effect=RuntimeError("cfg boom")):
            result = d.start()
        assert result is False


# ---------------------------------------------------------------------------
# shutdown: scheduler stopped
# ---------------------------------------------------------------------------


class TestDaemonShutdown:

    def test_shutdown_calls_scheduler_stop(self, tmp_path):
        d = _make_daemon(tmp_path)
        d.setup_logging()
        mock_scheduler = MagicMock()
        d.scheduler = mock_scheduler

        d.shutdown()

        mock_scheduler.stop.assert_called_once()

    def test_shutdown_removes_pid_file(self, tmp_path):
        d = _make_daemon(tmp_path)
        d.setup_logging()
        pid_file = tmp_path / "daemon.pid"
        pid_file.write_text("1234\n")
        d.scheduler = MagicMock()

        d.shutdown()

        assert not pid_file.exists()

    def test_shutdown_sets_running_false(self, tmp_path):
        d = _make_daemon(tmp_path)
        d.setup_logging()
        d.running = True
        d.scheduler = MagicMock()

        d.shutdown()

        assert d.running is False

    def test_shutdown_without_scheduler_does_not_raise(self, tmp_path):
        d = _make_daemon(tmp_path)
        d.setup_logging()
        assert d.scheduler is None
        d.shutdown()  # must not raise


class TestDaemonManagerVenvShim:

    def test_find_daemon_process_prefers_leaf_child_over_venv_shim(self, monkeypatch, tmp_path):
        import psutil
        from types import SimpleNamespace
        from siada.agent_hub.proactive.daemon_manager import DaemonManager

        shim = SimpleNamespace(open_files=lambda: [], info={
            "pid": 4840,
            "ppid": 100,
            "cmdline": ["C:\\venv\\Scripts\\python.exe", "-m", "siada.agent_hub.proactive"],
        })
        leaf = SimpleNamespace(open_files=lambda: [], info={
            "pid": 9400,
            "ppid": 4840,
            "cmdline": ["C:\\venv\\_python\\python.exe", "-m", "siada.agent_hub.proactive"],
        })
        monkeypatch.setattr(psutil, "process_iter", lambda attrs: [shim, leaf])

        manager = DaemonManager(tmp_path / "daemon.pid", tmp_path / "daemon.py")
        assert manager.get_pid() == 9400

    def test_stop_daemon_kills_leaf_and_waits_for_parent_shim(self, monkeypatch, tmp_path):
        import os
        import signal
        import psutil
        from types import SimpleNamespace
        from siada.agent_hub.proactive.daemon_manager import DaemonManager

        shim = SimpleNamespace(open_files=lambda: [], info={
            "pid": 4840,
            "ppid": 100,
            "cmdline": ["C:\\venv\\Scripts\\python.exe", "-m", "siada.agent_hub.proactive"],
        })
        leaf = SimpleNamespace(open_files=lambda: [], info={
            "pid": 9400,
            "ppid": 4840,
            "cmdline": ["C:\\venv\\_python\\python.exe", "-m", "siada.agent_hub.proactive"],
        })
        monkeypatch.setattr(psutil, "process_iter", lambda attrs: [shim, leaf])

        killed = []
        monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))

        # First poll: leaf gone, parent shim still exiting; second poll: both gone.
        shim_polls = iter([True, False])
        monkeypatch.setattr(
            psutil,
            "pid_exists",
            lambda pid: False if pid == 9400 else next(shim_polls, False),
        )

        manager = DaemonManager(tmp_path / "daemon.pid", tmp_path / "daemon.py")
        assert manager.stop_daemon(timeout=1) is True
        assert killed == [(9400, signal.SIGTERM)]


class TestWebUrlIpcFastPath:

    def test_handle_open_web_uses_ipc_status_without_psutil_scan(self, monkeypatch, tmp_path, capsys):
        import os
        import uuid
        import psutil
        from siada.agent_hub.proactive.web import INTERFACE_VERSION
        from siada.config.config_loader import ClientConfig
        from siada.entrypoint.helpers import daemon_commands

        monkeypatch.setattr("siada.foundation.constants.SIADA_HOME", tmp_path)
        monkeypatch.setattr(
            "siada.config.config_loader.load_conf",
            lambda: MagicMock(client_error=None, client_config=ClientConfig(enabled=True, port=4173)),
        )
        monkeypatch.setattr(
            daemon_commands,
            "_query_web_status",
            lambda: {
                "status": "ready",
                "pid": os.getpid(),
                "instance_id": str(uuid.uuid4()),
                "interface_version": INTERFACE_VERSION,
                "data_space": str(tmp_path.resolve()),
                "port": 50469,
                "url": "http://127.0.0.1:50469",
                "http_ready": True,
                "business_ready": True,
            },
        )
        monkeypatch.setattr(
            psutil,
            "process_iter",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("process_iter should not be called")),
        )

        rc = daemon_commands.handle_web_url()
        assert rc == 0
        assert capsys.readouterr().out.strip() == "http://127.0.0.1:50469"
