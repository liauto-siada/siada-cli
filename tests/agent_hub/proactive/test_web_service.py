"""Exercise real static HTTP serving, ownership and cleanup without models."""

import asyncio
import errno
import os
import socket
import threading
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siada.agent_hub.proactive.instance_lock import DaemonInstanceLock, is_daemon_command
from siada.agent_hub.proactive.web.app import MAX_REQUEST_BYTES, create_app
from siada.agent_hub.proactive.web.resources import locate_public_directory
from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime, bind_listener
from siada.config.config_loader import ClientConfig


@pytest.fixture
def public(tmp_path):
    directory = tmp_path / "public"
    directory.mkdir()
    (directory / "index.html").write_text("<html>V3 page</html>")
    (directory / "app.js").write_text("export const page = 'V3';")
    (directory / "styles.css").write_text("body { color: black; }")
    (directory / "protocol").mkdir()
    (directory / "protocol" / "card-content.schema.json").write_text("{}")
    return directory


@pytest.fixture
def client(public):
    app = create_app(public, 4173, lambda: {
        "status": "static_ready", "http_ready": True, "business_ready": False,
    })
    with TestClient(app, base_url="http://127.0.0.1:4173") as connection:
        yield connection


@pytest.mark.parametrize("path, content_type", [
    ("/", "text/html"), ("/app.js", "text/javascript"),
    ("/styles.css", "text/css"), ("/protocol/card-content.schema.json", "application/json"),
])
def test_assets_have_browser_content_types_and_security_headers(client, path, content_type):
    response = client.get(path)
    assert response.status_code == 200
    assert content_type in response.headers["content-type"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "connect-src 'self'" in response.headers["content-security-policy"]


def test_api_cannot_fall_through_to_sample_or_static_content(client):
    status = client.get("/api/status").json()
    assert status["http_ready"] and not status["business_ready"]
    for path in ["/api/home", "/api/journal/judge", "/api"]:
        response = client.get(path)
        assert response.status_code == 503
        assert response.json()["code"] == "business_services_unavailable"


@pytest.mark.parametrize("path", ["/.env", "/dev/server.mjs", "/tests/test.py", "/private.sqlite3"])
def test_private_and_hidden_files_are_not_public(public, client, path):
    file = public / path.lstrip("/")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("private")
    assert client.get(path).status_code == 404


def test_outside_symlink_cannot_be_served(public, client, tmp_path):
    private = tmp_path / "private.json"
    private.write_text("private")
    (public / "outside.json").symlink_to(private)
    assert client.get("/outside.json").status_code == 404


def test_requests_enforce_listener_host_and_same_origin_json(client):
    assert client.get("/", headers={"Host": "evil.example:4173"}).status_code == 403
    assert client.post("/api/entries", json={}).status_code == 403
    assert client.post("/api/entries", json={}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post(
        "/api/entries", content="text", headers={"Origin": "http://127.0.0.1:4173"},
    ).status_code == 415
    response = client.post(
        "/api/entries", json={}, headers={"Origin": "http://127.0.0.1:4173"},
    )
    assert response.status_code == 503
    assert "access-control-allow-origin" not in response.headers


def test_input_limit_checks_declared_and_streamed_bodies(client):
    headers = {"Origin": "http://127.0.0.1:4173", "Content-Type": "application/json"}
    assert client.post("/api/entries", content=b"x" * (MAX_REQUEST_BYTES + 1), headers=headers).status_code == 413
    assert client.post(
        "/api/entries", content=iter([b"x" * MAX_REQUEST_BYTES, b"x"]), headers=headers,
    ).status_code == 413
    assert client.post(
        "/api/entries", content=b"", headers={**headers, "Content-Length": "9" * 5000},
    ).status_code == 413


def test_future_routes_are_registered_before_unavailable_api_boundary(public):
    def configure(app: FastAPI):
        @app.get("/api/example")
        async def example():
            return {"saved": True}
    app = create_app(public, 4173, lambda: {}, configure)
    with TestClient(app, base_url="http://127.0.0.1:4173") as client:
        assert client.get("/api/example").json() == {"saved": True}
        assert client.get("/api/other").status_code == 503


def test_checkout_resources_do_not_depend_on_current_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    public = locate_public_directory()
    assert (public / "index.html").is_file()
    assert public.name == "public"


def test_distribution_resources_are_resolved_from_metadata(monkeypatch, tmp_path, public):
    import siada
    monkeypatch.setattr(siada, "__file__", str(tmp_path / "site-packages" / "siada" / "__init__.py"))
    distribution = SimpleNamespace(
        files=[Path("siada_ui/public/index.html")],
        locate_file=lambda entry: public / "index.html",
    )
    monkeypatch.setattr(metadata, "distribution", lambda name: distribution)
    assert locate_public_directory() == public


def test_missing_packaged_resources_fail_explicitly(monkeypatch, tmp_path):
    import siada
    monkeypatch.setattr(siada, "__file__", str(tmp_path / "site-packages" / "siada" / "__init__.py"))
    monkeypatch.setattr(metadata, "distribution", lambda name: SimpleNamespace(files=[]))
    with pytest.raises(FileNotFoundError, match="index.html"):
        locate_public_directory()


def test_tarball_junction_resources_resolved_when_record_missing(monkeypatch, tmp_path):
    import subprocess
    import sys
    import siada

    site_packages = tmp_path / "site-packages"
    hashed_pkg = site_packages / "_siada_pkg_abc123" / "siada"
    hashed_pkg.mkdir(parents=True)
    (hashed_pkg / "__init__.py").write_text("")
    sibling_public = site_packages / "siada_ui" / "public"
    sibling_public.mkdir(parents=True)
    (sibling_public / "index.html").write_text("<html>tarball</html>")

    mounted_siada = site_packages / "siada"
    if sys.platform == "win32":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(mounted_siada), str(hashed_pkg)],
            check=True,
            capture_output=True,
        )
    else:
        mounted_siada.symlink_to(hashed_pkg, target_is_directory=True)

    monkeypatch.setattr(siada, "__file__", str(mounted_siada / "__init__.py"))
    monkeypatch.setattr(metadata, "distribution", lambda name: SimpleNamespace(files=None))
    assert locate_public_directory() == sibling_public.resolve()


def make_runtime(public, tmp_path, port=0, **kwargs):
    return ProactiveWebRuntime(
        ClientConfig(True, port), tmp_path, public_dir=public, **kwargs,
    )


@pytest.mark.parametrize("occupied", [False, True])
def test_real_listener_port_discovery_restart_and_cleanup(public, tmp_path, occupied):
    reservation = socket.socket()
    reservation.bind(("127.0.0.1", 0))
    preferred = reservation.getsockname()[1]
    if occupied:
        reservation.listen()
    else:
        reservation.close()
    runtime = make_runtime(public, tmp_path, preferred)
    try:
        runtime.start()
        first = runtime.wait_for_listener()
        assert first["status"] == "static_ready", first
        assert first["port_changed"] is occupied
        assert (first["port"] != preferred) is occupied
        assert first["pid"] == os.getpid()
        assert not first["business_ready"]
        with httpx.Client() as client:
            assert client.get(first["url"]).text == "<html>V3 page</html>"
            assert client.get(first["url"] + "/api/status").json()["instance_id"] == first["instance_id"]
        # Disconnecting the page does not stop its owning runtime.
        assert httpx.get(first["url"]).status_code == 200
        runtime.start()
        assert runtime.get_status()["instance_id"] == first["instance_id"]
        runtime.stop()
        assert runtime.get_status()["status"] == "stopped"
        assert not runtime._thread.is_alive()
        with pytest.raises(httpx.ConnectError):
            httpx.get(first["url"], timeout=0.5)
        runtime.start()
        second = runtime.wait_for_listener()
        assert second["http_ready"]
        assert second["instance_id"] != first["instance_id"]
    finally:
        runtime.stop()
        reservation.close()


def test_disabled_service_never_creates_thread(public, tmp_path):
    runtime = ProactiveWebRuntime(ClientConfig(), tmp_path, public_dir=public)
    runtime.start()
    assert runtime.get_status()["status"] == "disabled"
    assert runtime._thread is None
    runtime.stop()


def test_invalid_resource_tree_reports_unavailable_and_releases_listener(tmp_path):
    runtime = make_runtime(tmp_path / "absent", tmp_path)
    runtime.start()
    status = runtime.wait_for_listener()
    assert status["status"] == "unavailable"
    assert "resources" in status["error"]
    runtime.stop()
    assert not runtime._thread.is_alive()


def test_non_conflict_bind_error_is_not_treated_as_occupied(public, tmp_path):
    runtime = make_runtime(public, tmp_path)
    listener = socket.socket()
    attempts = []
    class DeniedSocket:
        def setsockopt(self, *args): listener.setsockopt(*args)
        def bind(self, address):
            attempts.append(address)
            raise PermissionError(errno.EACCES, "permission denied")
        def close(self): listener.close()
    with patch("siada.agent_hub.proactive.web.runtime.socket.socket", return_value=DeniedSocket()):
        with pytest.raises(PermissionError):
            bind_listener(4173)
    assert attempts == [("127.0.0.1", 4173)]
    with patch(
        "siada.agent_hub.proactive.web.runtime.bind_listener",
        side_effect=PermissionError(errno.EACCES, "permission denied"),
    ):
        runtime.start()
        status = runtime.wait_for_listener()
        runtime.stop()
    assert status["status"] == "unavailable"
    assert "PermissionError" in status["error"]
    assert listener.fileno() == -1


def test_service_initialization_and_close_own_same_loop(public, tmp_path):
    events = []
    class Services:
        def __bool__(self):
            return False
        async def initialize(self):
            events.append(("initialize", threading.get_ident(), asyncio.get_running_loop()))
        async def close(self):
            events.append(("close", threading.get_ident(), asyncio.get_running_loop()))
        def configure_routes(self, app):
            @app.get("/api/example")
            async def example():
                return {"saved": True}
    runtime = make_runtime(public, tmp_path, services=Services())
    try:
        runtime.start()
        status = runtime.wait_for_listener()
        assert status["business_ready"]
        assert httpx.get(status["url"] + "/api/example").json() == {"saved": True}
    finally:
        runtime.stop()
    assert [event[0] for event in events] == ["initialize", "close"]
    assert events[0][1:] == events[1][1:]
    assert events[0][1] != threading.get_ident()
    assert events[0][2].is_closed()


def test_stop_during_initialization_cleans_partial_services(public, tmp_path):
    entered, closed = threading.Event(), threading.Event()
    class Services:
        async def initialize(self):
            entered.set()
            await asyncio.Event().wait()
        async def close(self):
            closed.set()
        def configure_routes(self, app): pass
    runtime = make_runtime(public, tmp_path, services=Services())
    runtime.start()
    assert entered.wait(2)
    runtime.stop(timeout=3)
    assert closed.is_set()
    assert not runtime._thread.is_alive()
    assert runtime.get_status()["status"] == "stopped"


def test_daemon_lock_excludes_concurrent_owners_and_can_be_reacquired(tmp_path):
    first = DaemonInstanceLock(tmp_path / "daemon.lock")
    second = DaemonInstanceLock(tmp_path / "daemon.lock")
    try:
        assert first.acquire()
        assert not second.acquire()
        first.release()
        assert second.acquire()
        assert (tmp_path / "daemon.lock").exists()
    finally:
        first.release()
        second.release()


def test_process_identity_does_not_match_incidental_module_text():
    assert is_daemon_command(["python", "-m", "siada.agent_hub.proactive"])
    assert not is_daemon_command(["python", "-c", "import siada.agent_hub.proactive"])
    assert not is_daemon_command(["python", "-m", "tests.agent_hub.proactive"])