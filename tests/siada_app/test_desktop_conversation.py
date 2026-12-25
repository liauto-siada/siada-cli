"""Exercise the shared conversation client against the real page host."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.config.config_loader import ClientConfig
from siada_ui.acp_host import BrowserAcpHost


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "siada_app" / "acp-fixture.py"


def test_desktop_conversation_uses_page_host(tmp_path, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the shared conversation client test")
    host = BrowserAcpHost(command=(sys.executable, str(FIXTURE)), workspace=tmp_path)
    monkeypatch.setattr("siada_ui.acp_host.BrowserAcpHost", lambda: host)
    runtime = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path)
    runtime.start()
    try:
        status = runtime.wait_for_listener()
        result = subprocess.run(
            [node, "--test", str(Path(__file__).with_name("desktop-conversation.test.cjs"))],
            cwd=ROOT, capture_output=True, text=True, timeout=40, check=False,
            env={**os.environ, "SIADA_DESKTOP_ACP_TEST_ORIGIN": status["url"],
                 "SIADA_DESKTOP_ACP_TEST_WORKSPACE": str(tmp_path)},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(host.connections) == 1
        connection = next(iter(host.connections.values()))
        assert connection.process.returncode is None
        prompts = [
            frame["message"] for frame in connection.frames
            if frame["direction"] == "client" and frame["message"].get("method") == "session/prompt"
        ]
        assert len(prompts) == 3
        assert "blob" not in prompts[0]["params"]["prompt"][-1]
        assert connection.replay_bytes < 512 * 1024
    finally:
        runtime.stop()