"""Check that the desktop build uses npm's registry and pins the tarball."""

import io
import json
import os
import platform
import shutil
import subprocess
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "siada_app" / "bundle-agent-desktop.sh"


@pytest.mark.skipif(
    not shutil.which("npm") or platform.machine() not in {"arm64", "x86_64"},
    reason="requires npm and a supported build architecture",
)
def test_bundle_uses_configured_npm_registry_and_rejects_changed_tarball(tmp_path):
    package = {"name": "agent-desktop", "version": "1.3.1"}
    tarball_path = "/agent-desktop/-/agent-desktop-1.3.1.tgz"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tarball:
        manifest = json.dumps(package).encode()
        entry = tarfile.TarInfo("package/package.json")
        entry.size = len(manifest)
        tarball.addfile(entry, io.BytesIO(manifest))
    requests = []

    class Registry(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/agent-desktop":
                release = {**package, "dist": {"tarball": registry_url + tarball_path}}
                content = json.dumps({"versions": {package["version"]: release}}).encode()
            elif self.path == tarball_path:
                content = buffer.getvalue()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    # Keep any accidental direct curl request out of the network.
    curl = tmp_path / "curl"
    curl.write_text("#!/bin/sh\nexit 99\n")
    curl.chmod(0o755)
    user_config = tmp_path / "npmrc"
    global_config = tmp_path / "global-npmrc"
    global_config.touch()
    npm_env = {
        key: value
        for key, value in os.environ.items()
        if not key.lower().startswith("npm_config_")
    }
    contents = tmp_path / "App.app" / "Contents"
    (contents / "Helpers").mkdir(parents=True)
    with ThreadingHTTPServer(("127.0.0.1", 0), Registry) as registry:
        registry_url = f"http://127.0.0.1:{registry.server_port}"
        user_config.write_text(f"registry={registry_url}\n")
        thread = threading.Thread(target=registry.serve_forever)
        thread.start()
        try:
            result = subprocess.run(
                ["bash", str(SCRIPT), str(tmp_path), str(contents), "ai.siada.desktop"],
                env={
                    **npm_env,
                    "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
                    "npm_config_cache": str(tmp_path / "npm-cache"),
                    "npm_config_userconfig": str(user_config),
                    "npm_config_globalconfig": str(global_config),
                    "NO_PROXY": "127.0.0.1",
                    "no_proxy": "127.0.0.1",
                },
                capture_output=True,
                text=True,
                timeout=15,
            )
        finally:
            registry.shutdown()
            thread.join()

    assert "/agent-desktop" in requests
    assert tarball_path in requests
    assert result.returncode == 1, result.stdout + result.stderr
    assert "agent-desktop-1.3.1.tgz: FAILED" in result.stdout
    assert not list((contents / "Helpers").iterdir())