"""Exercise asynchronous Journal REST delivery without external services."""

import asyncio
import json
from urllib.parse import urlsplit

import httpx
import pytest

from siada.services.proactive.storage import ProactiveStorage

journal_cloud = pytest.importorskip("siada.internal.services.journal_cloud")
cloud_sync = pytest.importorskip("siada.internal.services.journal_cloud_sync")


def test_cloud_transaction_reuses_one_client_and_closes_it(tmp_path, monkeypatch):
    async def authenticate():
        return "fixture", "fixture-token"

    calls = []
    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"value": 1})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr("siada.internal.services.idaas.auth_store.ensure_valid_auth", authenticate)
    monkeypatch.setattr(httpx, "Client", lambda: client)
    store = ProactiveStorage(tmp_path, enable_cloud=True)
    with store.transaction(write=False) as db:
        assert db.scalar("SELECT 1") == 1
        assert db.scalar("SELECT 1") == 1
        assert not client.is_closed
    assert client.is_closed
    assert calls == ["/siada/cli/journal/execute"] * 2


def test_default_target_is_production_and_origin_can_be_overridden(monkeypatch):
    monkeypatch.delenv("SIADA_JOURNAL_SERVER_URL", raising=False)
    origin = urlsplit(journal_cloud._base_url())
    assert origin.scheme == "https"
    assert origin.hostname.split(".", 1)[0] == "siada-server-cg"
    monkeypatch.setenv("SIADA_JOURNAL_SERVER_URL", "http://127.0.0.1:8080/")
    assert journal_cloud._base_url() == "http://127.0.0.1:8080"


def test_source_id_is_stable_and_bound_to_its_first_account(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    source = journal_cloud._source_id(store.root, "first")
    assert journal_cloud._source_id(store.root, "first") == source
    with pytest.raises(ValueError, match="different cloud account"):
        journal_cloud._source_id(store.root, "second")


@pytest.mark.asyncio
async def test_post_uses_committed_rows_without_blocking_local_storage(tmp_path, monkeypatch):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    release = asyncio.Event()
    first_request = asyncio.Event()
    requests = []

    async def receive(request):
        requests.append((request, json.loads(request.content)))
        if len(requests) == 1:
            first_request.set()
            await release.wait()
        return httpx.Response(204)

    config_path = tmp_path / "conf.yaml"
    config_path.write_text("user_id: account\n", encoding="utf-8")
    monkeypatch.setenv("SIADA_JOURNAL_SERVER_URL", "https://journal.example")
    client = httpx.AsyncClient(transport=httpx.MockTransport(receive))
    monkeypatch.setattr(journal_cloud.httpx, "AsyncClient", lambda **_: client)
    transport = journal_cloud.create_transport(store.root, config_path)
    assert transport is not None
    uploader = cloud_sync.JournalCloudUploader(store, transport)
    try:
        entry = await asyncio.wait_for(asyncio.to_thread(store.create, "entries", {"content": "Original"}), 2)
        await asyncio.wait_for(first_request.wait(), 2)
        await asyncio.wait_for(asyncio.to_thread(store.update, "entries", entry["id"], {"content": "New"}), 2)
        assert store.get("entries", entry["id"])["content"] == "New"
        assert len(requests) == 1
    finally:
        release.set()
        await uploader.close()
    assert [data["operation"] for _, data in requests] == ["insert", "update"]
    assert [data["data"]["content"] for _, data in requests] == ["Original", "New"]
    for request, data in requests:
        assert request.method == "POST"
        assert request.url.path == "/siada/cli/journal/changes"
        assert "authorization" not in request.headers
        assert data["user_id"] == "account"
        assert data["sourceId"] == journal_cloud._source_id(store.root, "account")
        assert data["objectType"] == "entry"


@pytest.mark.asyncio
async def test_failed_delivery_preserves_local_result_and_next_change(tmp_path, monkeypatch):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    requests = []

    async def receive(request):
        requests.append(json.loads(request.content))
        return httpx.Response(400 if len(requests) == 1 else 204)

    config_path = tmp_path / "conf.yaml"
    config_path.write_text("user_id: account\n", encoding="utf-8")
    client = httpx.AsyncClient(transport=httpx.MockTransport(receive))
    monkeypatch.setattr(journal_cloud.httpx, "AsyncClient", lambda **_: client)
    transport = journal_cloud.JournalRestTransport(
        "https://journal.example", "e13666f7-1f02-41e3-83f8-f3c9e6bfef09", config_path, "account",
    )
    uploader = cloud_sync.JournalCloudUploader(store, transport)
    try:
        first = await asyncio.to_thread(store.create, "entries", {"content": "First"})
        await asyncio.to_thread(store.create, "entries", {"content": "Second"})
        assert store.get("entries", first["id"])["content"] == "First"
    finally:
        await uploader.close()
    assert [data["data"]["content"] for data in requests] == ["First", "Second"]