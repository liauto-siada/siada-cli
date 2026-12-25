"""Real browser-facing WebSocket and stdio process lifecycle coverage."""

import asyncio
import json
import os
import sys
from pathlib import Path

import psutil
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from siada.agent_hub.proactive.web.app import create_app
from siada_ui.acp_host import BrowserAcpHost, COOKIE

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/ui/fixtures/acp_agent.py"
LIFECYCLE_FIXTURE = ROOT / "tests/ui/fixtures/acp_lifecycle.py"


@pytest.fixture
def host_client(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    host = BrowserAcpHost(command=(sys.executable, str(FIXTURE)), workspace=tmp_path)
    app = create_app(ROOT / "siada_ui/public", 4173, lambda: {})
    # Routes must precede the app's catch-all API/static routes.
    routes = list(app.router.routes)
    app.router.routes.clear()
    host.configure_routes(app, 4173)
    app.router.routes.extend(routes)
    with TestClient(app, base_url="http://127.0.0.1:4173") as client:
        assert client.get("/api/acp/host").status_code == 200
        yield host, client, tmp_path
        client.portal.call(host.close)


def socket(client, client_id="test-client"):
    return client.websocket_connect(
        f"ws://127.0.0.1:4173/api/acp?clientId={client_id}", headers={"Origin": "http://127.0.0.1:4173"},
    )


def rpc(ws, request_id, method, params=None):
    ws.send_json({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
    return response(ws, request_id)


def response(ws, request_id):
    while True:
        event = ws.receive_json()
        assert event["type"] == "host/frame", event
        frame = event["frame"]
        if frame["direction"] == "agent" and frame["message"].get("id") == request_id:
            return frame["message"]


def setup(ws, workspace):
    assert ws.receive_json()["type"] == "host/snapshot"
    initialized = rpc(ws, "init", "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert initialized["result"]["agentCapabilities"]["loadSession"]
    return rpc(ws, "new", "session/new", {"cwd": str(workspace), "mcpServers": []})["result"]["sessionId"]


@pytest.mark.parametrize("home_name", ["user", "user with spaces", "用户"])
def test_default_workspace_is_created_under_user_home(tmp_path, monkeypatch, home_name):
    home = tmp_path / home_name
    service_cwd = tmp_path / "service"
    service_cwd.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.chdir(service_cwd)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    host = BrowserAcpHost(command=(sys.executable, str(FIXTURE)))
    workspace = (home / ".siada-cli" / "workspace" / "code_space").resolve()
    assert workspace.is_dir()
    assert host.workspace == workspace
    assert BrowserAcpHost().workspace == workspace
    app = create_app(ROOT / "siada_ui/public", 4173, lambda: {})
    routes = list(app.router.routes)
    app.router.routes.clear()
    host.configure_routes(app, 4173)
    app.router.routes.extend(routes)
    with TestClient(app, base_url="http://127.0.0.1:4173") as client:
        try:
            assert client.get("/api/acp/host").json()["workspace"] == str(workspace)
            with socket(client) as ws:
                setup(ws, workspace)
                connection = next(iter(host.connections.values()))
                assert Path(psutil.Process(connection.process.pid).cwd()).resolve() == workspace
        finally:
            client.portal.call(host.close)


def test_explicit_workspace_takes_precedence_over_default(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    host = BrowserAcpHost(workspace=tmp_path)
    assert host.workspace == tmp_path.resolve()
    assert not home.exists()


def test_real_sdk_process_tool_multiturn_and_same_process_reconnect(host_client):
    host, client, workspace = host_client
    with socket(client) as ws:
        session_id = setup(ws, workspace)
        result = rpc(ws, "tool", "session/prompt", {
            "sessionId": session_id, "prompt": [{"type": "text", "text": "tool"}],
        })
        assert result["result"]["stopReason"] == "end_turn"
        assert (workspace / "proof.txt").read_text() == "Synthetic tool output"
        pid = next(iter(host.connections.values())).process.pid
    with socket(client) as ws:
        snapshot = ws.receive_json()
        assert next(iter(host.connections.values())).process.pid == pid
        assert any(f["message"].get("method") == "session/update" for f in snapshot["frames"])
        result = rpc(ws, "followup", "session/prompt", {
            "sessionId": session_id, "prompt": [{"type": "text", "text": "followup"}],
        })
        assert result["result"]["stopReason"] == "end_turn"
        # Repeated request identities are not written to stdio again.
        ws.send_json({"jsonrpc": "2.0", "id": "followup", "method": "session/prompt",
                     "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "followup"}]}})
        rpc(ws, "barrier", "session/list")
        persisted = json.loads((workspace / f"{session_id}.json").read_text())
        assert sum(m["content"] == "followup" for m in persisted["messages"]) == 1


def test_running_turn_survives_disconnect_then_cancel_and_permission(host_client):
    host, client, workspace = host_client
    with socket(client) as ws:
        session_id = setup(ws, workspace)
        ws.send_json({"jsonrpc": "2.0", "id": "wait", "method": "session/prompt",
                     "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "wait"}]}})
        while True:
            event = ws.receive_json()
            if event["frame"]["message"].get("method") == "session/update":
                break
    with socket(client) as ws:
        snapshot = ws.receive_json()
        assert not any(f["direction"] == "agent" and f["message"].get("id") == "wait"
                       for f in snapshot["frames"])
        ws.send_json({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})
        assert response(ws, "wait")["result"]["stopReason"] == "cancelled"
        ws.send_json({"jsonrpc": "2.0", "id": "permission", "method": "session/prompt",
                     "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "permission"}]}})
        while True:
            frame = ws.receive_json()["frame"]
            if frame["direction"] == "agent" and frame["message"].get("method") == "session/request_permission":
                permission = frame["message"]
                break
        ws.send_json({"jsonrpc": "2.0", "id": permission["id"],
                     "result": {"outcome": {"outcome": "selected", "optionId": "allow"}}})
        assert response(ws, "permission")["result"]["stopReason"] == "end_turn"


def test_origin_and_owner_isolation(host_client):
    host, client, _ = host_client
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/acp?clientId=test", headers={"Origin": "http://evil.example"}):
            pass
    cookie = client.cookies.get(COOKIE)
    client.cookies.clear()
    with pytest.raises(WebSocketDisconnect):
        with socket(client):
            pass
    client.cookies.set(COOKIE, cookie)
    with socket(client) as ws:
        assert ws.receive_json()["frames"] == []
    assert len(host.connections) == 1
    client.cookies.clear()
    client.get("/api/acp/host")
    with socket(client) as ws:
        assert ws.receive_json()["frames"] == []
    assert len(host.connections) == 2


def test_turn_completes_without_a_subscriber_and_replays_its_terminal_result(host_client):
    host, client, workspace = host_client
    with socket(client) as ws:
        session_id = setup(ws, workspace)
        ws.send_json({"jsonrpc": "2.0", "id": "background", "method": "session/prompt",
                     "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "wait"}]}})
        while ws.receive_json()["frame"]["message"].get("method") != "session/update":
            pass
    (workspace / "release").write_text("release")
    async def finished():
        async with asyncio.timeout(5):
            connection = next(iter(host.connections.values()))
            while not any(f["direction"] == "agent" and f["message"].get("id") == "background"
                          for f in connection.frames):
                await asyncio.sleep(0.01)
    client.portal.call(finished)
    with socket(client) as ws:
        snapshot = ws.receive_json()
        terminal = next(f["message"] for f in snapshot["frames"]
                        if f["direction"] == "agent" and f["message"].get("id") == "background")
        assert terminal["result"]["stopReason"] == "end_turn"


def test_replay_capacity_stops_instead_of_dropping_output(host_client, monkeypatch):
    host, client, workspace = host_client
    with socket(client) as ws:
        setup(ws, workspace)
        connection = next(iter(host.connections.values()))
        monkeypatch.setattr("siada_ui.acp_host.MAX_REPLAY_BYTES", connection.replay_bytes)
        ws.send_json({"jsonrpc": "2.0", "id": "overflow", "method": "session/list", "params": {}})
        assert ws.receive_json()["type"] == "host/error"
        client.portal.call(connection.process.wait)
        assert connection.process.returncode is not None


def test_release_retained_client_frees_capacity_and_is_owner_scoped(host_client, monkeypatch):
    host, client, _ = host_client
    monkeypatch.setattr("siada_ui.acp_host.MAX_CLIENTS", 1)
    with socket(client, "retained") as ws:
        assert ws.receive_json()["type"] == "host/snapshot"
    connection = next(iter(host.connections.values()))
    cookie = client.cookies.get(COOKIE)
    assert client.get("/api/acp/clients").json()["clients"][0]["clientId"] == "retained"
    with socket(client, "replacement") as ws:
        assert ws.receive_json()["type"] == "host/error"
    client.cookies.clear()
    client.get("/api/acp/host")
    headers = {"Origin": "http://127.0.0.1:4173"}
    assert client.get("/api/acp/clients").json()["clients"] == []
    assert client.request("DELETE", "/api/acp/clients/retained", headers=headers, json={}).status_code == 404
    assert connection.process.returncode is None
    client.cookies.clear()
    client.cookies.set(COOKIE, cookie)
    assert client.request("DELETE", "/api/acp/clients/retained", json={}).status_code == 403
    result = client.request("DELETE", "/api/acp/clients/retained", headers=headers, json={})
    assert result.status_code == 200 and result.json()["clients"] == []
    assert connection.process.returncode is not None
    with socket(client, "replacement") as ws:
        assert ws.receive_json()["type"] == "host/snapshot"


def test_release_connected_client_closes_view_and_cleans_process(host_client):
    host, client, workspace = host_client
    with socket(client) as ws:
        session_id = setup(ws, workspace)
        ws.send_json({"jsonrpc": "2.0", "id": "wait", "method": "session/prompt",
                     "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "wait"}]}})
        while ws.receive_json()["frame"]["message"].get("method") != "session/update":
            pass
        connection = next(iter(host.connections.values()))
        result = client.request("DELETE", "/api/acp/clients/test-client",
                                headers={"Origin": "http://127.0.0.1:4173"}, json={})
        assert result.status_code == 200
        while (event := ws.receive_json())["type"] == "host/frame":
            pass
        assert event["type"] == "host/status"
        assert connection.process.returncode is not None
        assert host.connections == {}


def test_artifact_access_is_session_and_workspace_scoped_and_inert(host_client):
    host, client, workspace = host_client
    with socket(client) as ws:
        session_id = setup(ws, workspace)
        rpc(ws, "write", "session/prompt", {
            "sessionId": session_id, "prompt": [{"type": "text", "text": "tool"}],
        })
        params = {"clientId": "test-client", "sessionId": session_id, "path": "proof.txt"}
        response = client.get("/api/acp/files", params=params)
        assert response.status_code == 200 and response.text == "Synthetic tool output"
        assert response.headers["content-type"].startswith("text/plain")
        assert response.headers["x-content-type-options"] == "nosniff"
        location = client.get("/api/acp/file-location", params=params)
        assert location.json() == {"path": str((workspace / "proof.txt").resolve())}
        (workspace / "unsafe.html").write_text("<script>alert(1)</script>")
        response = client.get("/api/acp/files", params={**params, "path": "unsafe.html"})
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/plain")
        preview = client.get("/api/acp/file-preview", params={**params, "path": "unsafe.html"})
        assert preview.status_code == 200 and preview.headers["content-type"].startswith("text/html")
        assert "sandbox allow-scripts" in preview.headers["content-security-policy"]
        assert "frame-ancestors 'self'" in preview.headers["content-security-policy"]
        (workspace / "binary.bin").write_bytes(b"\0binary")
        assert client.get("/api/acp/file-preview", params={**params, "path": "binary.bin"}).status_code == 415
        assert client.get("/api/acp/files", params={**params, "download": True}).headers["content-disposition"].startswith("attachment")
        assert client.get("/api/acp/files", params={**params, "sessionId": "unknown"}).status_code == 404
        assert client.get("/api/acp/files", params={**params, "clientId": "unknown"}).status_code == 404
        assert client.get("/api/acp/files", params={**params, "path": "missing"}).status_code == 404
        (workspace.parent / "outside.txt").write_text("outside workspace")
        (workspace / "escape").symlink_to(workspace.parent / "outside.txt")
        for path in ["../outside.txt", str(workspace.parent / "outside.txt"), "escape"]:
            assert client.get("/api/acp/files", params={**params, "path": path}).status_code == 403
            assert client.get("/api/acp/file-preview", params={**params, "path": path}).status_code == 403
            assert client.get("/api/acp/file-location", params={**params, "path": path}).status_code == 403
        client.cookies.clear()
        assert client.get("/api/acp/files", params=params).status_code == 403
        assert client.get("/api/acp/file-location", params=params).status_code == 403
        client.get("/api/acp/host")
        assert client.get("/api/acp/files", params=params).status_code == 404


def test_artifact_size_is_bounded(host_client, monkeypatch):
    _, client, workspace = host_client
    monkeypatch.setattr("siada_ui.acp_host.MAX_ARTIFACT_BYTES", 3)
    with socket(client) as ws:
        session_id = setup(ws, workspace)
        (workspace / "large.txt").write_text("too large")
        response = client.get("/api/acp/files", params={
            "clientId": "test-client", "sessionId": session_id, "path": "large.txt",
        })
        assert response.status_code == 404


def test_release_does_not_wait_for_a_blocked_stdin_writer(host_client):
    host, client, _ = host_client
    with socket(client) as ws:
        assert ws.receive_json()["type"] == "host/snapshot"
        connection = next(iter(host.connections.values()))

        async def release_with_writer_locked():
            async with connection.write_lock:
                return await asyncio.wait_for(host.release(client.cookies.get(COOKIE), "test-client"), 5)

        assert client.portal.call(release_with_writer_locked)
        assert connection.process.returncode is not None


def test_product_clients_share_one_real_acp_process_and_keep_their_channels(monkeypatch):
    monkeypatch.setattr("siada_ui.acp_host.MAX_CLIENTS", 1)
    host = BrowserAcpHost(workspace=ROOT)
    app = create_app(ROOT / "siada_ui/public", 4173, lambda: {},
                     lambda app: host.configure_routes(app, 4173))
    origin = "http://127.0.0.1:4173"

    def initialize(ws, name):
        response = rpc(ws, "init", "initialize", {
            "protocolVersion": 1, "clientCapabilities": {}, "clientInfo": {"name": name, "version": "1"},
        })["result"]
        assert response["agentInfo"]["name"] == "siada"
        assert response["agentCapabilities"]["loadSession"]
        return response["agentCapabilities"]["_meta"]["siada"]

    with TestClient(app, base_url=origin) as client:
        try:
            assert client.get("/api/acp/host").status_code == 200
            browser_owner = client.cookies.get(COOKIE)
            with socket(client, "browser") as browser:
                assert browser.receive_json()["frames"] == []
                assert "conversationStatus" not in initialize(browser, "siada-web")
                browser_connection = host.connections[(browser_owner, "browser")]
                process = browser_connection.process

                client.cookies.clear()
                assert client.get("/api/acp/host").json()["clients"] == []
                desktop_owner = client.cookies.get(COOKIE)
                with socket(client, "desktop") as desktop:
                    desktop_snapshot = desktop.receive_json()
                    assert desktop_snapshot["frames"] == []
                    assert initialize(desktop, "siada-desktop")["conversationStatus"] is True
                    desktop_connection = host.connections[(desktop_owner, "desktop")]
                    assert desktop_connection.process is process
                    assert desktop_connection.instance_id != browser_connection.instance_id

                    client.cookies.clear()
                    client.cookies.set(COOKIE, browser_owner)
                    with socket(client, "browser") as reloaded:
                        assert reloaded.receive_json()["instanceId"] == browser_connection.instance_id
                    deleted = client.request("DELETE", "/api/acp/clients/browser",
                                             headers={"Origin": origin}, json={})
                    assert deleted.status_code == 200
                    assert browser.receive_json()["type"] == "host/status"
                    assert browser_connection.state == "exited"
                    assert desktop_connection.state == "running"
                    assert process.returncode is None
                    status = rpc(desktop, "status", "_session/status", {"sessionId": "missing"})
                    assert status["error"]["code"] == -32602

                    client.cookies.clear()
                    assert client.get("/api/acp/host").status_code == 200
                    dev_owner = client.cookies.get(COOKIE)
                    with socket(client, "dev") as dev:
                        assert dev.receive_json()["frames"] == []
                        assert initialize(dev, "siada-desktop")["conversationStatus"] is True
                        assert host.connections[(dev_owner, "dev")].process is process
                        client.portal.call(process.kill)
                        assert dev.receive_json()["type"] in {"host/status", "host/error"}
                        assert desktop.receive_json()["type"] in {"host/status", "host/error"}

                    async def wait_for_worker_exit():
                        await asyncio.wait_for(process.wait(), timeout=5)

                    client.portal.call(wait_for_worker_exit)
                    with socket(client, "dev") as restarted:
                        assert restarted.receive_json()["frames"] == []
                        assert initialize(restarted, "siada-desktop")["conversationStatus"] is True
                        assert host.connections[(dev_owner, "dev")].process is not process
        finally:
            client.portal.call(host.close)
    assert process.returncode is not None


async def wait_for_condition(condition, timeout=5):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


def process_alive(process):
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def assert_connection_cleaned(connection):
    assert connection.state == "exited"
    assert connection.process.returncode is not None
    assert connection.cleanup_task.done()
    assert all(task.done() for task in connection.tasks)
    assert connection.process._transport.is_closing()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process sessions and signals")
@pytest.mark.parametrize("operation", ["release", "close"])
def test_stop_reaps_real_command_in_an_independent_session(tmp_path, operation):
    async def run():
        host = BrowserAcpHost(
            command=(sys.executable, str(LIFECYCLE_FIXTURE), "command"), workspace=ROOT,
        )
        children = []
        unrelated = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(120)", start_new_session=True,
        )
        try:
            connection = await host.connection("owner", "command")
            await wait_for_condition(lambda: bool(connection.frames))
            def command_started():
                children[:] = psutil.Process(connection.process.pid).children(recursive=True)
                # A forked child is observable before start_new_session calls setsid.
                try:
                    return bool(children) and all(os.getpgid(child.pid) != connection.process.pid for child in children)
                except ProcessLookupError:
                    return False
            await wait_for_condition(command_started)
            if operation == "release":
                assert await host.release("owner", "command")
            else:
                await host.close()
            assert not any(process_alive(child) for child in children)
            assert unrelated.returncode is None
            assert_connection_cleaned(connection)
            assert not host.connections
        finally:
            for child in children:
                if process_alive(child):
                    child.kill()
            if unrelated.returncode is None:
                unrelated.kill()
            await unrelated.wait()
            await host.close()
    asyncio.run(run())


@pytest.mark.skipif(os.name == "nt", reason="POSIX process sessions and signals")
@pytest.mark.parametrize("parent_exits_first", [False, True])
def test_same_group_child_ignoring_term_is_reaped_even_after_parent_exit(tmp_path, parent_exits_first):
    async def run():
        host = BrowserAcpHost(
            command=(sys.executable, str(LIFECYCLE_FIXTURE), "same-group"), workspace=tmp_path,
        )
        child = None
        try:
            connection = await host.connection("owner", "group")
            await wait_for_condition(lambda: bool(connection.frames))
            child = psutil.Process(connection.frames[0]["message"]["result"]["pid"])
            assert os.getpgid(child.pid) == connection.process.pid
            if parent_exits_first:
                connection.process.stdin.write(b'{"jsonrpc":"2.0","method":"exit"}\n')
                await connection.process.stdin.drain()
                await wait_for_condition(lambda: connection.process.returncode is not None)
                # The child still owns stdout/stderr; EOF cannot drive cleanup.
                assert process_alive(child)
                await wait_for_condition(lambda: connection.state == "exited")
                assert not process_alive(child)
            await host.release("owner", "group")
            assert not process_alive(child)
            assert_connection_cleaned(connection)
        finally:
            if child is not None and process_alive(child):
                child.kill()
            await host.close()
    asyncio.run(run())


@pytest.mark.skipif(os.name == "nt", reason="POSIX process sessions and signals")
@pytest.mark.parametrize("failure", ["invalid", "client-capacity", "agent-capacity"])
def test_protocol_and_capacity_errors_run_full_cleanup(host_client, monkeypatch, failure):
    host, client, _ = host_client
    host.command = (sys.executable, str(LIFECYCLE_FIXTURE), "protocol-error")
    monkeypatch.setattr("siada_ui.acp_host.STOP_TIMEOUT", 0.2)
    child = None
    try:
        with socket(client) as ws:
            assert ws.receive_json()["type"] == "host/snapshot"
            event = ws.receive_json()
            child = psutil.Process(event["frame"]["message"]["result"]["pid"])
            connection = next(iter(host.connections.values()))
            if failure == "client-capacity":
                monkeypatch.setattr("siada_ui.acp_host.MAX_REPLAY_BYTES", connection.replay_bytes)
                method = "output"
            elif failure == "agent-capacity":
                request = {"jsonrpc": "2.0", "id": "overflow", "method": "output"}
                request_bytes = len(json.dumps(request, ensure_ascii=False).encode())
                monkeypatch.setattr(
                    "siada_ui.acp_host.MAX_REPLAY_BYTES", connection.replay_bytes + request_bytes,
                )
                method = "output"
            else:
                method = "invalid"
            ws.send_json({"jsonrpc": "2.0", "id": "overflow", "method": method})
            while (event := ws.receive_json())["type"] == "host/frame":
                pass
            assert event["type"] == "host/error"
        client.portal.call(wait_for_condition, lambda: connection.state == "exited")
        assert not process_alive(child)
        assert_connection_cleaned(connection)
        assert connection.error
    finally:
        if child is not None and process_alive(child):
            child.kill()


def test_graceful_close_retains_final_protocol_frame(tmp_path):
    async def run():
        host = BrowserAcpHost(
            command=(sys.executable, str(LIFECYCLE_FIXTURE), "graceful"), workspace=tmp_path,
        )
        try:
            connection = await host.connection("owner", "graceful")
            await wait_for_condition(lambda: bool(connection.frames))
            await host.release("owner", "graceful")
            assert connection.process.returncode == 0
            assert connection.frames[-1]["message"] == {
                "jsonrpc": "2.0", "id": "closed", "result": {"clean": True},
            }
            assert_connection_cleaned(connection)
        finally:
            await host.close()
    asyncio.run(run())


@pytest.mark.skipif(os.name == "nt", reason="POSIX process sessions and signals")
def test_cancelled_stop_waiter_does_not_cancel_shared_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr("siada_ui.acp_host.STOP_TIMEOUT", 0.2)
    async def run():
        host = BrowserAcpHost(
            command=(sys.executable, str(LIFECYCLE_FIXTURE), "independent"), workspace=tmp_path,
        )
        child = None
        try:
            connection = await host.connection("owner", "cancel")
            await wait_for_condition(lambda: bool(connection.frames))
            child = psutil.Process(connection.frames[0]["message"]["result"]["pid"])
            updates = asyncio.Queue()
            connection.subscribers.add(updates)
            waiter = asyncio.create_task(host.release("owner", "cancel"))
            await wait_for_condition(lambda: connection.cleanup_task is not None)
            cleanup_task = connection.cleanup_task
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            await asyncio.gather(host._stop(connection), host._stop(connection))
            await wait_for_condition(lambda: not host.connections)
            assert updates.get_nowait()["state"] == "exited"
            assert connection.cleanup_task is cleanup_task
            assert not cleanup_task.cancelled()
            assert not process_alive(child)
            assert_connection_cleaned(connection)
        finally:
            if child is not None and process_alive(child):
                child.kill()
            await host.close()
    asyncio.run(run())


@pytest.mark.skipif(os.name == "nt", reason="POSIX process sessions and signals")
def test_completed_detached_background_process_is_preserved(tmp_path):
    async def run():
        host = BrowserAcpHost(
            command=(sys.executable, str(LIFECYCLE_FIXTURE), "completed-background"), workspace=tmp_path,
        )
        background = None
        try:
            connection = await host.connection("owner", "background")
            await wait_for_condition(lambda: bool(connection.frames))
            background = psutil.Process(connection.frames[0]["message"]["result"]["pid"])
            await wait_for_condition(lambda: background.ppid() != connection.process.pid)
            await host.release("owner", "background")
            assert process_alive(background)
            assert_connection_cleaned(connection)
        finally:
            if background is not None and process_alive(background):
                background.kill()
            await host.close()
    asyncio.run(run())