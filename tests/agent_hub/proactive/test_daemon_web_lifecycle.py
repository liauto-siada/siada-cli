"""Run the daemon's real web and IPC lifecycle in an isolated data space."""

import logging
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from siada.agent_hub.proactive.daemon import SiadaDaemon
from siada.config.config_loader import ClientConfig, Config, ProactiveConfig
from siada.foundation.ipc_client import DaemonIPCClient


@pytest.fixture
def daemon(monkeypatch, tmp_path):
    import siada.agent_hub.proactive.daemon as daemon_module
    import siada.foundation.ipc as ipc

    monkeypatch.setattr(daemon_module, "SIADA_HOME", tmp_path)
    # macOS Unix sockets have a short pathname limit; pytest's default
    # per-test directory can exceed it before the listener is created.
    ipc_directory = tempfile.TemporaryDirectory(prefix="v3-ipc-", dir="/tmp")
    monkeypatch.setattr(ipc, "SIADA_HOME", Path(ipc_directory.name))
    config = Config(
        proactive_config=ProactiveConfig(enabled=False),
        client_config=ClientConfig(True, 0),
    )
    monkeypatch.setattr("siada.config.config_loader.load_conf", lambda: config)
    monkeypatch.setattr("siada.agent_hub.proactive.scheduler.ProactiveScheduler", MagicMock())
    monkeypatch.setattr("siada.services.auto_update.DaemonAutoUpdater", MagicMock())
    component = SiadaDaemon(workspace=str(tmp_path))
    component.logger = logging.getLogger("test.daemon.web")
    monkeypatch.setattr(component, "setup_logging", lambda: None)
    monkeypatch.setattr(component, "setup_signal_handlers", lambda: None)
    monkeypatch.setattr(component, "_start_headroom", lambda: None)
    monkeypatch.setattr(component, "_initialize_im_controllers", lambda: None)
    monkeypatch.setattr(component, "_find_existing_daemon", lambda: None)
    try:
        yield component
    finally:
        component.shutdown()
        ipc_directory.cleanup()


def test_daemon_start_serves_resources_and_ipc_shutdown_reclaims_thread(daemon, monkeypatch):
    captured = {}
    def run_loop():
        status = daemon._proactive_web.wait_for_listener()
        assert status["status"] == "ready", status
        assert status["business_ready"]
        assert daemon._proactive_web.services.runtime.storage.path.is_file()
        captured.update(status)
        assert httpx.get(status["url"]).status_code == 200
        with DaemonIPCClient(timeout=1) as client:
            assert client.proactive_web_status() == status
        daemon.shutdown()
    monkeypatch.setattr(daemon, "run_loop", run_loop)
    assert daemon.start()
    assert not daemon.running
    assert not daemon._proactive_web._thread.is_alive()
    assert not daemon._ipc_server._acceptor_thread.is_alive()
    with pytest.raises(httpx.ConnectError):
        httpx.get(captured["url"], timeout=0.5)


def test_daemon_web_failure_does_not_stop_other_components(daemon, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "siada.agent_hub.proactive.web.runtime.locate_public_directory",
        lambda: tmp_path / "missing",
    )
    def run_loop():
        status = daemon._proactive_web.wait_for_listener()
        assert status["status"] == "unavailable"
        assert daemon.running
        daemon.scheduler.start.assert_called_once()
        daemon.shutdown()
    monkeypatch.setattr(daemon, "run_loop", run_loop)
    assert daemon.start()
    assert daemon.get_proactive_web_status()["status"] == "unavailable"


def test_daemon_initialization_failure_cleans_web_and_ipc(daemon, monkeypatch):
    def fail_after_initialization():
        daemon._proactive_web.start()
        assert daemon._proactive_web.wait_for_listener()["http_ready"]
        raise RuntimeError("other component failed")
    original = daemon.initialize_components
    def initialize():
        original()
        fail_after_initialization()
    monkeypatch.setattr(daemon, "initialize_components", initialize)
    assert not daemon.start()
    assert not daemon._proactive_web._thread.is_alive()
    assert not daemon._ipc_server._acceptor_thread.is_alive()
    assert daemon._instance_lock.acquire()


def test_disabled_and_invalid_config_are_reported_without_starting_web(daemon):
    daemon._initialize_proactive_web(Config())
    assert daemon.get_proactive_web_status()["status"] == "disabled"
    daemon._initialize_proactive_web(Config(client_error="client.port is invalid"))
    assert daemon.get_proactive_web_status()["status"] == "unavailable"
    assert daemon._proactive_web is None


def test_quick_note_shares_direct_save_receipt(daemon):
    daemon._initialize_proactive_web(Config(client_config=ClientConfig(True, 0)))
    web = daemon._proactive_web
    web.start()
    status = web.wait_for_listener()
    assert status["business_ready"], status
    origin = status["url"]
    body = {"requestId": "quick-retry", "content": "测试一下"}
    with httpx.Client(base_url=origin, headers={"Origin": origin}) as client:
        quick = client.post("/api/entries/quick", json=body)
        assert quick.status_code == 201, quick.text
        retry = client.post("/api/entries/quick", json=body)
        assert retry.json() == quick.json()
        direct = client.post("/api/entries", json={**body, "saveMode": "raw"})
        assert direct.status_code == 201, direct.text
        assert quick.json() == {"id": direct.json()["entry"]["id"]}
        assert direct.json()["entry"]["record_type"] == "raw"
        assert "runId" not in direct.json()
        invalid = client.post("/api/entries/quick", json={"requestId": "empty", "content": " "})
        assert 400 <= invalid.status_code < 500


@pytest.mark.parametrize("settings, dispatches", [({}, True), ({"enable_cloud": False}, False)])
def test_cloud_setting_controls_dispatch_through_local_listener(daemon, monkeypatch, settings, dispatches):
    pytest.importorskip("siada.internal.services.journal_cloud_sync")
    from siada.services.proactive.db.journal_db import CloudJournalDBService

    create_entry = CloudJournalDBService.create_entry
    writes = []

    def track_write(db, entry, archive):
        row = create_entry(db, entry, archive)
        writes.append(row["id"])
        return row

    monkeypatch.setattr(CloudJournalDBService, "create_entry", track_write)
    config = ClientConfig.from_dict({"enabled": True, "port": 0, **settings})
    daemon._initialize_proactive_web(Config(client_config=config))
    web = daemon._proactive_web
    web.start()
    status = web.wait_for_listener()
    assert status["business_ready"], status
    response = httpx.post(
        status["url"] + "/api/entries/quick", headers={"Origin": status["url"]},
        json={"requestId": "cloud-setting", "content": "Saved locally"},
    )
    assert response.status_code == 201, response.text
    entry_id = response.json()["id"]
    assert web.services.runtime.storage.get("entries", entry_id)["content"] == "Saved locally"
    assert writes == ([entry_id] if dispatches else [])