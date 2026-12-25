"""Verify the real detached daemon entry point without user-state side effects."""

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

from siada.foundation.ipc_client import DaemonIPCClient


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX detached-process verification")
def test_page_survives_launching_process_and_stops_on_daemon_signal(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="v3-detached-", dir="/tmp") as directory:
        root = Path(directory)
        (root / "conf.yaml").write_text(
            "client:\n  enabled: true\n  port: 0\n"
            "proactive:\n  enabled: false\n"
            "auto_update:\n  enabled: false\n"
            "memory:\n  enabled: false\n"
        )
        # Keep real configuration, scheduler, daemon, HTTP and IPC execution.
        # Isolate user settings and out-of-scope IM/headroom integrations.
        (root / "sitecustomize.py").write_text(
            "import os\n"
            "from pathlib import Path\n"
            "import siada.foundation.constants as constants\n"
            "constants.SIADA_HOME = Path(os.environ['SIADA_WEB_TEST_ROOT'])\n"
            "from siada.config import config_loader\n"
            "from siada.config.mcp_config import MCPConfig\n"
            "config_loader.MCPConfigLoader.load_config = staticmethod(lambda: MCPConfig())\n"
            "config_loader.load_user_model_config = lambda: None\n"
            "config_loader._load_sub_agent_registry_config = lambda: None\n"
            "from siada.agent_hub.proactive.daemon import SiadaDaemon\n"
            "SiadaDaemon._initialize_im_controllers = lambda self: None\n"
            "SiadaDaemon._start_headroom = lambda self: None\n"
            "SiadaDaemon._find_existing_daemon = lambda self: None\n"
            "from siada.agent_hub.proactive.daemon_manager import DaemonManager\n"
            "import subprocess\n"
            "import webbrowser\n"
            "import sys\n"
            "marker = constants.SIADA_HOME / 'owned.pid'\n"
            "spawn = subprocess.Popen\n"
            "def record_owned(*args, **kwargs):\n"
            "    child = spawn(*args, **kwargs)\n"
            "    if args and list(args[0])[:3] == [sys.executable, '-m', 'siada.agent_hub.proactive']:\n"
            "        marker.write_text(str(child.pid))\n"
            "    return child\n"
            "subprocess.Popen = record_owned\n"
            "def find_owned(self):\n"
            "    if not marker.exists():\n"
            "        return None\n"
            "    pid = int(marker.read_text())\n"
            "    try:\n"
            "        os.kill(pid, 0)\n"
            "    except ProcessLookupError:\n"
            "        return None\n"
            "    return pid\n"
            "DaemonManager._find_daemon_process = find_owned\n"
            "webbrowser.open = lambda url: False\n"
        )
        environment = dict(os.environ)
        environment.update(
            SIADA_WEB_TEST_ROOT=str(root), SIADA_REMOTE_MODEL_CONFIG="0",
            PYTHONPATH=str(root) + os.pathsep + str(Path(__file__).resolve().parents[3]),
        )
        # The short-lived launcher uses the real manager and Popen detachment,
        # but restricts PID discovery to the process it created.
        launcher = """
import subprocess
from pathlib import Path
from siada.agent_hub.proactive.daemon_manager import DaemonManager
from siada.agent_hub.proactive import daemon
created = []
spawn = subprocess.Popen
def record(*args, **kwargs):
    child = spawn(*args, **kwargs)
    created.append(child)
    return child
subprocess.Popen = record
manager = DaemonManager(Path('unused.pid'), Path(daemon.__file__))
manager._find_daemon_process = lambda: next(
    (child.pid for child in created if child.poll() is None), None)
started, pid = manager.ensure_daemon()
assert started and pid
print(pid)
"""
        result = subprocess.run(
            [sys.executable, "-c", launcher],
            env=environment, cwd=root, capture_output=True, text=True, timeout=20,
        )
        assert result.returncode == 0, result.stderr
        pid = int(result.stdout.strip().splitlines()[-1])
        import siada.foundation.ipc as ipc
        monkeypatch.setattr(ipc, "SIADA_HOME", root)
        status = None
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                with DaemonIPCClient(timeout=0.5) as client:
                    status = client.proactive_web_status() if client.is_connected else None
                if status and status.get("http_ready"):
                    break
                time.sleep(0.1)
            assert status and status["http_ready"], status
            assert status["pid"] == pid
            assert status["status"] == "ready" and status["business_ready"]
            assert (root / "proactive" / "proactive.sqlite3").is_file()
            assert httpx.get(status["url"]).status_code == 200
            # The launching Python process has already exited. The daemon
            # remains accessible in its own POSIX session.
            assert os.getsid(pid) == pid
            assert httpx.get(status["url"] + "/api/status").json()["pid"] == pid
            for command in ["--daemon-status", "--open-web"]:
                managed = subprocess.run(
                    [sys.executable, "-m", "siada.entrypoint.launch_ui_with_acp", command],
                    env=environment, cwd=root, capture_output=True, text=True, timeout=20,
                )
                assert managed.returncode == 0, managed.stderr
                assert status["url"] in managed.stdout
                assert "ready" in managed.stdout
            previous_instance = status["instance_id"]
            restarted = subprocess.run(
                [sys.executable, "-m", "siada.entrypoint.launch_ui_with_acp", "--restart-daemon"],
                env=environment, cwd=root, capture_output=True, text=True, timeout=25,
            )
            pid = int((root / "owned.pid").read_text())
            assert restarted.returncode == 0, restarted.stderr
            with DaemonIPCClient(timeout=1) as client:
                status = client.proactive_web_status()
            assert status["pid"] == pid
            assert status["instance_id"] != previous_instance
            assert status["url"] in restarted.stdout
            assert httpx.get(status["url"]).status_code == 200
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 10
            listener_stopped = False
            while time.monotonic() < deadline:
                try:
                    httpx.get(status["url"], timeout=0.3)
                except httpx.ConnectError:
                    listener_stopped = True
                if listener_stopped and not (root / "daemon.sock").exists():
                    break
                time.sleep(0.1)
            else:
                pytest.fail("Daemon shutdown did not reclaim HTTP and IPC listeners")
            assert not (root / "daemon.sock").exists()
        finally:
            # Only ever signal the synthetic daemon created by this test.
            if (root / "owned.pid").exists():
                pid = int((root / "owned.pid").read_text())
            try:
                import psutil
                process = psutil.Process(pid)
                process.wait(timeout=3)
            except psutil.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            except psutil.NoSuchProcess:
                pass