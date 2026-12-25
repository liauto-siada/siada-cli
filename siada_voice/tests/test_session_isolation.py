"""Tests verifying strict per-session isolation across API, LLM client, and image-dedup proxy."""
from __future__ import annotations

import base64
import importlib.util
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from starlette.testclient import TestClient

from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, LLMConfig
from skydive_agent.llm.client import LLMCallResult, UnifiedDualModeLLM


class _SessionMockLLM:
    def __init__(self, session_id: str = "default") -> None:
        self.session_id = session_id
        self.last_usage: dict[str, Any] = {}
        self.last_ttft_ms: float | None = 5.0
        self.seen_sessions: list[str] = []
        self.released: list[str] = []

    def for_session(self, session_id: str) -> "_SessionMockLLM":
        child = _SessionMockLLM(session_id=session_id)
        child.seen_sessions = self.seen_sessions
        child.released = self.released
        return child

    async def stream_fast_action(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        self.seen_sessions.append(self.session_id)
        yield f'say "reply for {self.session_id}"\n'

    async def reflect_low_thinking(self, messages: list[dict[str, Any]]) -> LLMCallResult:
        return LLMCallResult(content='{"task_completed": true, "should_continue": false, "next_action_plan": ""}')

    async def release_remote_session(self) -> None:
        self.released.append(self.session_id)

    async def aclose(self) -> None:
        return None


def _load_proxy_module():
    proxy_path = Path(__file__).resolve().parent.parent / "scripts" / "image_dedup_proxy.py"
    spec = importlib.util.spec_from_file_location("image_dedup_proxy", proxy_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_api_multi_session_isolation(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    cfg.agent.reflect_mode = "smart"

    mock_llm = _SessionMockLLM()
    rt = SkyDiveRuntime(cfg, llm=mock_llm, asr=MockASR())
    app = create_app(cfg, runtime=rt)

    with TestClient(app) as client:
        r_a = client.post(
            "/v1/input/text",
            headers={"X-SkyDive-Session-Id": "alice"},
            json={"text": "Alice private task", "wait": True},
        )
        assert r_a.status_code == 200
        assert r_a.json()["session_id"] == "alice"

        r_b = client.post(
            "/v1/input/text",
            params={"session_id": "bob"},
            json={"text": "Bob private task", "wait": True},
        )
        assert r_b.status_code == 200
        assert r_b.json()["session_id"] == "bob"

        # History files and content are strictly isolated
        hist_a = client.get("/v1/history", headers={"X-SkyDive-Session-Id": "alice"}).text
        hist_b = client.get("/v1/history", headers={"X-SkyDive-Session-Id": "bob"}).text
        assert "Alice private task" in hist_a and "Bob private task" not in hist_a
        assert "Bob private task" in hist_b and "Alice private task" not in hist_b

        # Clearing Alice's context does not touch Bob's context
        ctx_b_before = client.get("/v1/context", headers={"X-SkyDive-Session-Id": "bob"}).json()
        assert ctx_b_before["kept_turns"] > 0

        clr = client.post("/v1/context/clear", headers={"X-SkyDive-Session-Id": "alice"})
        assert clr.status_code == 200
        assert client.get("/v1/context", headers={"X-SkyDive-Session-Id": "alice"}).json()["kept_turns"] == 0
        assert client.get("/v1/context", headers={"X-SkyDive-Session-Id": "bob"}).json()["kept_turns"] == ctx_b_before["kept_turns"]

        # Sessions listing shows default + alice + bob
        sess_resp = client.get("/v1/sessions").json()
        sids = {s["session_id"] for s in sess_resp["sessions"]}
        assert {"alice", "bob"}.issubset(sids)

        # Deleting Alice releases her remote session without touching Bob
        del_r = client.delete("/v1/sessions/alice")
        assert del_r.status_code == 200 and del_r.json()["deleted"] is True
        assert "alice" in mock_llm.released
        assert "bob" not in mock_llm.released


def test_image_dedup_proxy_session_isolation() -> None:
    mod = _load_proxy_module()
    cache = mod._SessionImageCache(max_sessions=8, max_images_per_session=2, session_ttl_s=3600)

    # Session A stores img_a1 and img_a2
    cache.bucket("alice").put("k1", "data:image/jpeg;base64,ALICE1")
    cache.bucket("alice").put("k2", "data:image/jpeg;base64,ALICE2")

    # Session B fills its own LRU (capacity=2) -> must NOT evict Alice's images or read Alice's keys
    cache.bucket("bob").put("b1", "data:image/jpeg;base64,BOB1")
    cache.bucket("bob").put("b2", "data:image/jpeg;base64,BOB2")
    cache.bucket("bob").put("b3", "data:image/jpeg;base64,BOB3")

    assert cache.bucket("bob").get("k1") is None
    assert cache.bucket("alice").get("k1") == "data:image/jpeg;base64,ALICE1"
    assert cache.bucket("alice").get("k2") == "data:image/jpeg;base64,ALICE2"
    assert cache.bucket("bob").get("b1") is None  # evicted only within bob's bucket
    assert cache.bucket("bob").get("b3") == "data:image/jpeg;base64,BOB3"

    # Releasing Alice leaves Bob intact
    assert cache.release("alice") is True
    assert cache.bucket("alice").get("k1") is None
    assert cache.bucket("bob").get("b3") == "data:image/jpeg;base64,BOB3"


def test_unified_llm_for_session_headers_and_keys() -> None:
    base = UnifiedDualModeLLM(LLMConfig(base_url="http://127.0.0.1:8002/v1"), session_id="base_sid")
    base._dedup_checked = True
    base._dedup_enabled = True

    s1 = base.for_session("alice")
    s2 = base.for_session("bob")

    assert s1._headers()["X-SkyDive-Session-Id"] == "alice"
    assert s2._headers()["X-SkyDive-Session-Id"] == "bob"
    assert s1._client is base._client
    assert s1._owns_client is False

    img_url = "data:image/jpeg;base64," + base64.b64encode(b"fakejpeg").decode("ascii")
    msgs = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": img_url}}]}]

    _, sent1 = s1._compress_images(msgs)
    s1._uploaded_img_keys.update(sent1)

    # Bob has NOT uploaded this image yet even though Alice did -> must send full data URL + cache_key
    wire_b, sent2 = s2._compress_images(msgs)
    assert len(sent2) == 1
    assert wire_b[0]["content"][0]["image_url"]["url"] == img_url
    assert "cache_key" in wire_b[0]["content"][0]["image_url"]
