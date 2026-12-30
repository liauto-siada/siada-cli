"""Activate the local Siada page service and launch the Desktop App."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from siada.config.conf_store import update_conf
from siada.desktop_app import paths


def _enable_client_flag(data: dict) -> bool:
    """Ensure client.enabled is set to True in conf.yaml."""
    client = data.setdefault("client", {})
    if not isinstance(client, dict):
        raise ValueError("client must be a YAML mapping in ~/.siada-cli/conf.yaml")
    if client.get("enabled") is True:
        return False
    client["enabled"] = True
    return True


def enable_client_config() -> None:
    """Enable client.enabled in ~/.siada-cli/conf.yaml."""
    if not update_conf(_enable_client_flag):
        raise RuntimeError(
            "Failed to enable client.enabled. Check ~/.siada-cli/conf.yaml."
        )


def ensure_daemon_ready(cli_executable: Path | None = None) -> str:
    """Restart the local daemon and verify --web-url returns a local HTTP URL."""
    cli = cli_executable or paths.current_cli_executable()
    subprocess.run(
        [str(cli), "--restart-daemon"],
        check=True,
        timeout=90,
    )
    result = subprocess.run(
        [str(cli), "--web-url"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    url = result.stdout.strip()
    if not (url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:")):
        raise RuntimeError(f"Unexpected local page service URL: {url!r}")
    return url


def launch_desktop_app(install_path: Path, cli_executable: Path | None = None) -> None:
    """Launch the installed Desktop App on macOS or Windows."""
    cli = cli_executable or paths.current_cli_executable()
    if sys.platform == "darwin":
        subprocess.run(
            ["open", "-n", "--env", f"SIADA_APP_ACP_COMMAND={cli}", str(install_path)],
            check=True,
            timeout=30,
        )
        return
    if sys.platform.startswith("win"):
        exe = install_path if install_path.is_file() else install_path / "Siada.exe"
        env = {**os.environ, "SIADA_APP_ACP_COMMAND": str(cli)}
        creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        subprocess.Popen(
            [str(exe)],
            cwd=str(exe.parent),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
        return
    raise RuntimeError(f"Unsupported platform for launching desktop app: {sys.platform}")


def activate_and_launch(
    install_path: Path,
    *,
    launch: bool = True,
    cli_executable: Path | None = None,
) -> str:
    """Enable client config, verify local page service, and optionally launch the app."""
    enable_client_config()
    url = ensure_daemon_ready(cli_executable=cli_executable)
    if launch:
        launch_desktop_app(install_path, cli_executable=cli_executable)
    return url
