"""Activate the desktop using the newly installed interpreter and data directory."""

import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import psutil

from siada.agent_hub.proactive.instance_lock import is_daemon_command
from siada.config.conf_store import get_conf_path, update_conf
from siada.entrypoint.helpers.daemon_commands import (
    _status_matches_current_daemon,
    _validate_web_address,
)
from siada.foundation.ipc_client import DaemonIPCClient


def enable_client(data: dict) -> bool:
    client = data.setdefault("client", {})
    if not isinstance(client, dict):
        raise ValueError("client must be a YAML mapping")
    if client.get("enabled") is True:
        return False
    client["enabled"] = True
    return True


def query_status() -> dict | None:
    # Cold imports can delay the IPC handshake well past the interactive CLI timeout.
    with DaemonIPCClient(timeout=15) as client:
        return client.proactive_web_status() if client.is_connected else None


def current_daemon() -> psutil.Process | None:
    status = query_status()
    if status is None:
        return None
    if not _status_matches_current_daemon(status):
        raise RuntimeError("Cannot identify the daemon for this data directory.")
    process = psutil.Process(status["pid"])
    if process.uids().real != os.getuid() or not is_daemon_command(process.cmdline()):
        raise RuntimeError("The page service does not belong to this user's Siada daemon.")
    return process


def launch(python: str) -> subprocess.Popen:
    return subprocess.Popen(
        [python, "-m", "siada.agent_hub.proactive"], cwd=Path.home(),
        start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, env={**os.environ, "PYTHONSAFEPATH": "1"},
    )


def verify_service(child: subprocess.Popen, cli: Path) -> str:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise RuntimeError("Daemon exited. Check ~/.siada-cli/logs/siada_daemon.log.")
        status = query_status()
        if status and status.get("pid") == child.pid and status.get("status") in {"disabled", "unavailable"}:
            raise RuntimeError(status.get("error") or "The client service is disabled.")
        if status and status.get("pid") == child.pid and status.get("business_ready"):
            url = _validate_web_address(status)
            if subprocess.check_output([cli, "--web-url"], text=True, timeout=30).strip() != url:
                raise RuntimeError("The installed CLI selected a different page service.")
            connection = http.client.HTTPConnection("127.0.0.1", status["port"], timeout=5)
            try:
                connection.request("GET", "/api/status")
                response = connection.getresponse()
                actual = json.load(response)
                if (response.status != 200 or actual.get("instance_id") != status["instance_id"]
                        or actual.get("url") != url or actual.get("business_ready") is not True):
                    raise RuntimeError("The desktop service identity changed during startup.")
            finally:
                connection.close()
            return url
        time.sleep(0.25)
    raise TimeoutError("The new page service did not become ready in 60 seconds.")


def activate(cli: Path, app: Path, backup: Path) -> None:
    previous = current_daemon()
    config = get_conf_path()
    saved = backup / "conf.yaml"
    if config.is_file():
        shutil.copy2(config, saved)
    if not update_conf(enable_client):
        raise RuntimeError("Failed to enable client.enabled. Check ~/.siada-cli/conf.yaml.")
    stopped = None
    child = None
    try:
        if previous:
            interpreter = previous.cmdline()[0]
            previous.terminate()
            previous.wait(timeout=15)
            stopped = interpreter
        child = launch(sys.executable)
        url = verify_service(child, cli)
        print(f"Verified Siada desktop service at {url} (PID {child.pid})", flush=True)
        subprocess.run(["open", "-n", "--env", f"SIADA_APP_ACP_COMMAND={cli}", app], check=True)
    except BaseException:
        if child and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        if saved.exists():
            saved.replace(config)
        else:
            config.unlink(missing_ok=True)
        if stopped:
            launch(stopped)
        raise


if __name__ == "__main__":
    try:
        activate(*(Path(value) for value in sys.argv[1:]))
    except (OSError, RuntimeError, ValueError, psutil.Error, subprocess.SubprocessError) as error:
        raise SystemExit(f"Desktop activation failed. {error}") from error